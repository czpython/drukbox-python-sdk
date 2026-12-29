"""SDK-only tests against a fake httpx server via respx.

The SDK's contract is "speak HTTP to the sandbox service correctly,
parse the responses into typed records, raise typed errors on
non-success codes." No SSH, no provisioning, no real network. respx
gives us a controllable transport layer so every test stays in-process.
"""

# Tests legitimately read the SDK's internal _client / _client_loop to
# verify lifecycle + loop-binding behaviour. Suppressing here rather
# than promoting them to public API or adding test-only accessors.
# pyright: reportPrivateUsage=false

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
import respx

from drukbox_sdk import (
    DeletedSandboxHost,
    HTTPProxy,
    HTTPProxyAttachment,
    Issuer,
    PublishedService,
    SandboxAPI,
    SandboxAuthError,
    SandboxCapacityError,
    SandboxConflictError,
    SandboxNotFoundError,
    SandboxProviderUnavailableError,
    SandboxProvisioningError,
    SandboxResponseError,
    SandboxUnavailableError,
    SandboxValidationError,
    Secret,
    Service,
    ServiceAccount,
)

BASE_URL = "https://sandbox.test"


def _doctor_payload(**overrides: Any) -> dict[str, Any]:
    """One canonical /doctor payload used across tests; overrides per case."""

    payload: dict[str, Any] = {
        "ok": True,
        "active_provider": "aws",
        "tailnet": True,
        "checks": [
            {
                "name": "db",
                "status": "ok",
                "detail": "select 1 -> 1",
                "latency_ms": 2,
                "hint": None,
            },
            {
                "name": "provider",
                "status": "ok",
                "detail": "account=111122223333 arn=arn:aws:iam::111122223333:user/drukbox",
                "latency_ms": 142,
                "hint": None,
            },
            {
                "name": "tailscale",
                "status": "ok",
                "detail": "tailnet=example.ts.net devices=3",
                "latency_ms": 88,
                "hint": None,
            },
        ],
    }
    payload.update(overrides)
    return payload


def _host_payload(**overrides: Any) -> dict[str, Any]:
    """One canonical host payload used across tests; overrides per case."""

    payload: dict[str, Any] = {
        "id": str(uuid4()),
        "name": "host-abc",
        "service_account": "admin",
        "status": "provisioning",
        "provider": "exe",
        "image": "ghcr.io/drukbox/sandbox:test",
        "instance_type": None,
        "disk_gb": None,
        "egress": "all",
        "external_ssh_host": "203.0.113.42",
        "external_ssh_port": 22,
        "ssh_username": "exedev",
        "internal_ssh_host": "host-abc.example.ts.net",
        "known_hosts": "ssh-ed25519 AAAA...\n",
        "tailscale_device_id": None,
        "private_key": None,
        "last_error": "",
        "created_at": "2026-05-28T12:00:00+00:00",
        "updated_at": "2026-05-28T12:00:00+00:00",
        "activated_at": None,
        "expires_at": None,
    }
    payload.update(overrides)
    return payload


def _template_payload(**overrides: Any) -> dict[str, Any]:
    """One canonical template payload used across tests. Each case overrides fields."""

    payload: dict[str, Any] = {
        "id": str(uuid4()),
        "provider": "exe",
        "base_image": "ubuntu-24.04",
        "setup_script_hash": "ab12" * 16,
        "label": "Python tools",
        "image": "",
        "status": "building",
        "last_error": "",
        "created_at": "2026-08-24T12:00:00+00:00",
        "updated_at": "2026-08-24T12:00:00+00:00",
        "last_used_at": None,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
async def api() -> AsyncGenerator[SandboxAPI, None]:
    """Fresh SandboxAPI per test. Closed via finalizer."""

    client = SandboxAPI(base_url=BASE_URL, token="t-test", timeout=5.0)
    yield client
    await client.aclose()


@respx.mock
async def test_create_host_posts_payload_and_returns_parsed_host(api: SandboxAPI):
    expires_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    payload = _host_payload(expires_at=expires_at.isoformat())
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(202, json=payload),
    )

    host = await api.create_host(
        image="ghcr.io/drukbox/sandbox:test",
        env={"FOO": "bar"},
        expires_at=expires_at,
        idempotency_key="agent-run-42",
    )

    assert route.called
    sent = route.calls.last.request
    assert sent.headers["Authorization"] == "Bearer t-test"
    assert sent.headers["Accept"] == "application/json"
    assert sent.headers["Idempotency-Key"] == "agent-run-42"
    body = sent.content.decode()
    assert '"image":"ghcr.io/drukbox/sandbox:test"' in body
    assert '"env":{"FOO":"bar"}' in body
    assert f'"expires_at":"{expires_at.isoformat()}"' in body

    assert host.id == payload["id"]
    assert host.external_ssh_host == payload["external_ssh_host"]
    assert host.external_ssh_port == payload["external_ssh_port"]
    assert host.ssh_username == payload["ssh_username"]
    assert host.internal_ssh_host == payload["internal_ssh_host"]
    assert host.tailscale_device_id is None
    assert host.activated_at is None
    assert host.expires_at == payload["expires_at"]


@respx.mock
async def test_create_host_omits_image_and_env_when_unset(api: SandboxAPI):
    """The service treats absence as "use defaults"; we must not send
    explicit nulls or empty dicts because the service distinguishes
    those from "key not present"."""

    payload = _host_payload()
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=payload),
    )

    await api.create_host()

    body = route.calls.last.request.content.decode()
    assert "image" not in body
    assert "env" not in body
    assert "expires_at" not in body
    assert "provider" not in body
    assert "instance_type" not in body
    assert "disk_gb" not in body
    assert "cpu" not in body
    assert "memory_gb" not in body
    assert "egress" not in body
    assert "template" not in body
    assert "Idempotency-Key" not in route.calls.last.request.headers


@respx.mock
async def test_create_host_permanent_sends_explicit_null(api: SandboxAPI):
    """``permanent=True`` opts out of expiry as the wire's explicit
    ``"expires_at":null`` — distinct from omitting it (default lease),
    covered by test_create_host_omits_image_and_env_when_unset."""

    payload = _host_payload(expires_at=None)
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=payload),
    )

    await api.create_host(permanent=True)

    assert '"expires_at":null' in route.calls.last.request.content.decode()


async def test_create_host_rejects_permanent_with_expires_at(api: SandboxAPI):
    with pytest.raises(ValueError, match="permanent"):
        await api.create_host(
            permanent=True,
            expires_at=datetime(2026, 9, 1, tzinfo=UTC),
        )


@respx.mock
async def test_create_host_sends_sizing_when_set(api: SandboxAPI):
    payload = _host_payload(instance_type="t3.xlarge", disk_gb=100)
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=payload),
    )

    host = await api.create_host(instance_type="t3.xlarge", disk_gb=100)

    body = route.calls.last.request.content.decode()
    assert '"instance_type":"t3.xlarge"' in body
    assert '"disk_gb":100' in body
    assert host.instance_type == "t3.xlarge"
    assert host.disk_gb == 100


@respx.mock
async def test_create_host_sends_cpu_and_memory_when_set(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=_host_payload()),
    )

    await api.create_host(cpu=8, memory_gb=16)

    body = route.calls.last.request.content.decode()
    assert '"cpu":8' in body
    assert '"memory_gb":16' in body


@respx.mock
async def test_create_host_sends_labels_when_set(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=_host_payload()),
    )

    await api.create_host(labels={"machine": "large"})
    await api.create_host()

    first, second = (json.loads(call.request.content) for call in route.calls)
    assert first == {"labels": {"machine": "large"}}
    assert second == {}


@respx.mock
async def test_list_deleted_hosts_sends_the_window_and_parses_each_record(api: SandboxAPI):
    record = {
        "id": str(uuid4()),
        "service_account": "druks-eu",
        "provider": "exe",
        "labels": {"machine": "large"},
        "instance_type": None,
        "cpu": 8,
        "memory_gb": 16,
        "created_at": "2026-01-01T00:00:00Z",
        "activated_at": "2026-01-01T00:00:20Z",
        "claimed_at": None,
        "deleted_at": "2026-01-01T01:00:00Z",
    }
    route = respx.get(f"{BASE_URL}/hosts/deleted").mock(
        return_value=httpx.Response(200, json=[record]),
    )
    since = datetime(2026, 1, 1, tzinfo=UTC)
    until = datetime(2026, 1, 2, tzinfo=UTC)

    hosts = await api.list_deleted_hosts(since=since, until=until)

    assert hosts == [DeletedSandboxHost(**record)]
    assert dict(route.calls.last.request.url.params) == {
        "since": "2026-01-01T00:00:00+00:00",
        "until": "2026-01-02T00:00:00+00:00",
    }


@respx.mock
async def test_create_host_sends_only_the_size_it_is_given(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=_host_payload()),
    )

    await api.create_host(cpu=4)

    body = route.calls.last.request.content.decode()
    assert '"cpu":4' in body
    assert "memory_gb" not in body


@respx.mock
async def test_create_host_sends_egress_when_set(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=_host_payload(egress="public")),
    )

    host = await api.create_host(egress="public")

    body = route.calls.last.request.content.decode()
    assert '"egress":"public"' in body
    assert host.egress == "public"


@respx.mock
async def test_create_host_sends_provider_when_set(api: SandboxAPI):
    payload = _host_payload(provider="hetzner")
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=payload),
    )

    host = await api.create_host(provider="hetzner")

    assert '"provider":"hetzner"' in route.calls.last.request.content.decode()
    assert host.provider == "hetzner"


@respx.mock
async def test_create_host_sends_template_when_set(api: SandboxAPI):
    payload = _host_payload()
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=payload),
    )

    template_id = uuid4()
    await api.create_host(template=template_id)

    assert f'"template":"{template_id}"' in route.calls.last.request.content.decode()


@respx.mock
async def test_create_host_409_when_template_is_building(api: SandboxAPI):
    template_id = uuid4()
    respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(
            409,
            json={"detail": f"template {template_id} is building"},
        ),
    )

    with pytest.raises(SandboxConflictError, match="is building"):
        await api.create_host(template=template_id)


@respx.mock
async def test_create_host_sends_secrets_with_only_the_fields_set(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=_host_payload()),
    )

    await api.create_host(
        secrets={
            "anthropic": Issuer(
                "https://mint.test/box-1/anthropic",
                headers={"Authorization": "Bearer d2d"},
                refresh="1h",
            ),
            "openai": Secret("sk-real"),
            "acme": Secret("ak_real", host="api.acme.test", auth_variable="ACME_TOKEN"),
        },
    )

    body = json.loads(route.calls.last.request.content)
    assert body["secrets"] == {
        "anthropic": {
            "issuer": {
                "url": "https://mint.test/box-1/anthropic",
                "headers": {"Authorization": "Bearer d2d"},
                "refresh": "1h",
            }
        },
        "openai": {"value": "sk-real"},
        "acme": {"value": "ak_real", "host": "api.acme.test", "auth_variable": "ACME_TOKEN"},
    }


@respx.mock
async def test_create_host_omits_secrets_when_unset(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=_host_payload()),
    )

    await api.create_host()

    assert "secrets" not in json.loads(route.calls.last.request.content)


@respx.mock
async def test_create_host_sends_service_and_accepts_secrets_only_when_set(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=_host_payload()),
    )

    await api.create_host(
        image="app:1",
        accepts_secrets=True,
        service=Service(command=["app", "serve"], port=8000, health_path="/health"),
    )
    assert json.loads(route.calls.last.request.content) == {
        "image": "app:1",
        "accepts_secrets": True,
        "service": {"command": ["app", "serve"], "port": 8000, "health_path": "/health"},
    }

    await api.create_host(image="app:1")
    assert json.loads(route.calls.last.request.content) == {"image": "app:1"}


@respx.mock
async def test_get_service_returns_the_published_address(api: SandboxAPI):
    respx.get(f"{BASE_URL}/hosts/h1/service").mock(
        return_value=httpx.Response(
            200,
            json={
                "command": ["app", "serve"],
                "port": 8000,
                "health_path": "/health",
                "http_host": "127.0.0.1",
                "http_port": 49213,
            },
        )
    )

    assert await api.get_service("h1") == PublishedService(
        command=["app", "serve"],
        port=8000,
        health_path="/health",
        http_host="127.0.0.1",
        http_port=49213,
    )


@respx.mock
async def test_add_secrets_posts_the_entries_and_returns_the_placeholders(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts/h1/secrets").mock(
        return_value=httpx.Response(
            201, json={"mail": "drk.h1.mail.x", "openai": "drk.h1.openai.y"}
        )
    )

    placeholders = await api.add_secrets(
        "h1",
        {
            "mail": Issuer(
                "https://mint.test/mail",
                {"X-Key": "k"},
                "45m",
                host="mail.example.com",
                auth_variable="MAIL_TOKEN",
            ),
            "openai": Secret("sk-real"),
        },
    )

    assert placeholders == {"mail": "drk.h1.mail.x", "openai": "drk.h1.openai.y"}
    assert json.loads(route.calls.last.request.content) == {
        "secrets": {
            "mail": {
                "host": "mail.example.com",
                "auth_variable": "MAIL_TOKEN",
                "issuer": {
                    "url": "https://mint.test/mail",
                    "headers": {"X-Key": "k"},
                    "refresh": "45m",
                },
            },
            "openai": {"value": "sk-real"},
        }
    }


@respx.mock
async def test_a_conflict_carries_the_error_code_of_the_service(api: SandboxAPI):
    respx.post(f"{BASE_URL}/hosts/h1/secrets").mock(
        return_value=httpx.Response(
            409,
            json={"detail": "the host already holds: openai", "error_code": "SECRET_EXISTS"},
        )
    )

    with pytest.raises(SandboxConflictError, match="already holds") as conflict:
        await api.add_secrets("h1", {"openai": Secret("sk-real")})
    assert conflict.value.error_code == "SECRET_EXISTS"


@respx.mock
async def test_create_host_keeps_an_empty_auth_prefix(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(201, json=_host_payload()),
    )
    custom = {"host": "api.acme.test", "auth_variable": "ACME_TOKEN", "auth_prefix": ""}

    await api.create_host(
        secrets={
            "acme": Secret("ak_real", **custom),
            "acme-minted": Issuer("https://mint.test/acme", {"X-Key": "k"}, "1h", **custom),
        },
    )

    body = json.loads(route.calls.last.request.content)
    assert body["secrets"]["acme"]["auth_prefix"] == ""
    assert body["secrets"]["acme-minted"]["auth_prefix"] == ""


def test_a_record_never_shows_its_credential():
    secret = Secret("VALUE_MARKER", host="api.acme.test", auth_variable="ACME_TOKEN")
    issuer = Issuer("https://mint.test/acme", {"Authorization": "ISSUER_MARKER"}, "1h")

    shown = repr({"acme": secret, "minted": issuer})

    assert "VALUE_MARKER" not in shown
    assert "ISSUER_MARKER" not in shown
    assert "api.acme.test" in shown and "https://mint.test/acme" in shown


def test_the_custom_service_fields_are_keywords():
    with pytest.raises(TypeError):
        Secret("ak_real", "api.acme.test")  # type: ignore[misc]
    with pytest.raises(TypeError):
        Issuer("https://mint.test", {"X-Key": "k"}, "1h", "api.acme.test")  # type: ignore[misc]


@respx.mock
async def test_create_host_409_without_the_secrets_proxy_raises_conflict(api: SandboxAPI):
    respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(
            409,
            json={
                "detail": "secrets need the secrets proxy, which this deployment lacks",
                "error_code": "SECRETS_PROXY_NOT_CONFIGURED",
            },
        ),
    )

    with pytest.raises(SandboxConflictError, match="secrets proxy"):
        await api.create_host(secrets={"openai": Secret("sk-real")})


@respx.mock
async def test_create_host_422_for_an_unknown_secret_service_raises_validation(api: SandboxAPI):
    respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(
            422,
            json={"detail": [{"loc": ["body", "secrets"], "msg": "unknown secret service 'acme'"}]},
        ),
    )

    with pytest.raises(SandboxValidationError, match="unknown secret service"):
        await api.create_host(secrets={"acme": Secret("ak_real")})


@respx.mock
async def test_get_host_returns_parsed_host(api: SandboxAPI):
    payload = _host_payload(status="active")
    respx.get(f"{BASE_URL}/hosts/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload),
    )

    host = await api.get_host(payload["id"])

    assert host.status == "active"
    assert host.provider == "exe"


@respx.mock
async def test_attach_is_alias_for_get_host(api: SandboxAPI):
    payload = _host_payload()
    route = respx.get(f"{BASE_URL}/hosts/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload),
    )

    via_attach = await api.attach(payload["id"])
    via_get = await api.get_host(payload["id"])

    assert via_attach == via_get
    # Two HTTP roundtrips; attach is not memoized.
    assert route.call_count == 2


@respx.mock
async def test_list_hosts_parses_each_record(api: SandboxAPI):
    payloads = [_host_payload(), _host_payload()]
    respx.get(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(200, json=payloads),
    )

    hosts = await api.list_hosts()

    assert len(hosts) == 2
    assert {h.id for h in hosts} == {p["id"] for p in payloads}


@respx.mock
async def test_host_carries_its_service_account(api: SandboxAPI):
    respx.get(f"{BASE_URL}/hosts/h1").mock(
        return_value=httpx.Response(200, json=_host_payload(service_account="druks-eu"))
    )

    host = await api.get_host("h1")

    assert host.service_account == "druks-eu"


@respx.mock
async def test_refresh_secret_posts_and_accepts_204(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/hosts/h1/secrets/github/refresh").mock(
        return_value=httpx.Response(204)
    )

    await api.refresh_secret("h1", "github")

    assert route.called
    assert not route.calls.last.request.content


@respx.mock
@pytest.mark.parametrize(
    "status, error",
    [
        (404, SandboxNotFoundError),
        (409, SandboxConflictError),
        (503, SandboxUnavailableError),
    ],
)
async def test_refresh_secret_raises_the_typed_error(
    api: SandboxAPI, status: int, error: type[Exception]
):
    respx.post(f"{BASE_URL}/hosts/h1/secrets/github/refresh").mock(
        return_value=httpx.Response(status, json={"detail": "no"})
    )

    with pytest.raises(error):
        await api.refresh_secret("h1", "github")


@respx.mock
async def test_create_service_account_returns_the_token_once(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/service-accounts").mock(
        return_value=httpx.Response(201, json={"name": "druks-eu", "token": "drkb_secret"})
    )

    account = await api.create_service_account("druks-eu")

    assert json.loads(route.calls.last.request.content) == {"name": "druks-eu"}
    assert account == ServiceAccount(name="druks-eu", token="drkb_secret")
    assert "drkb_secret" not in repr(account)


@respx.mock
async def test_create_service_account_409_raises_conflict(api: SandboxAPI):
    respx.post(f"{BASE_URL}/service-accounts").mock(
        return_value=httpx.Response(409, json={"detail": "exists"})
    )

    with pytest.raises(SandboxConflictError):
        await api.create_service_account("druks-eu")


@respx.mock
async def test_remove_service_account_swallows_204(api: SandboxAPI):
    route = respx.delete(f"{BASE_URL}/service-accounts/druks-eu").mock(
        return_value=httpx.Response(204)
    )

    await api.remove_service_account("druks-eu")

    assert route.called


@respx.mock
async def test_delete_host_swallows_204(api: SandboxAPI):
    host_id = uuid4()
    respx.delete(f"{BASE_URL}/hosts/{host_id}").mock(return_value=httpx.Response(204))

    # Should not raise and should not need a body.
    await api.delete_host(host_id)


@respx.mock
async def test_renew_host_posts_expires_at_and_returns_host(api: SandboxAPI):
    expires_at = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    payload = _host_payload(status="active", expires_at=expires_at.isoformat())
    route = respx.post(f"{BASE_URL}/hosts/{payload['id']}/renew").mock(
        return_value=httpx.Response(200, json=payload),
    )

    host = await api.renew_host(payload["id"], expires_at=expires_at)

    assert f'"expires_at":"{expires_at.isoformat()}"' in route.calls.last.request.content.decode()
    assert host.expires_at == payload["expires_at"]


@respx.mock
async def test_renew_host_omits_expires_at_when_unset(api: SandboxAPI):
    """Omitted expires_at means "extend by the default TTL"; the SDK must
    send an empty body, not an explicit null."""

    payload = _host_payload(status="active")
    route = respx.post(f"{BASE_URL}/hosts/{payload['id']}/renew").mock(
        return_value=httpx.Response(200, json=payload),
    )

    await api.renew_host(payload["id"])

    assert "expires_at" not in route.calls.last.request.content.decode()


@respx.mock
async def test_renew_host_404_raises_not_found(api: SandboxAPI):
    host_id = uuid4()
    respx.post(f"{BASE_URL}/hosts/{host_id}/renew").mock(
        return_value=httpx.Response(404, json={"detail": "host not found"}),
    )

    with pytest.raises(SandboxNotFoundError, match="host not found"):
        await api.renew_host(host_id)


@respx.mock
async def test_renew_host_409_when_not_renewable(api: SandboxAPI):
    host_id = uuid4()
    respx.post(f"{BASE_URL}/hosts/{host_id}/renew").mock(
        return_value=httpx.Response(409, json={"detail": "cannot renew a host in status error"}),
    )

    with pytest.raises(SandboxConflictError, match="cannot renew"):
        await api.renew_host(host_id)


@respx.mock
async def test_create_host_returns_private_key_when_provider_mints_one(api: SandboxAPI):
    """AWS with Tailscale-off mints a per-VM ed25519 keypair and returns
    the private half exactly once at create time. The SDK must round-trip
    it through to the caller."""

    pem = "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKE\n-----END OPENSSH PRIVATE KEY-----\n"
    payload = _host_payload(provider="aws", private_key=pem, external_ssh_host="ec2-x.example")
    respx.post(f"{BASE_URL}/hosts").mock(return_value=httpx.Response(201, json=payload))

    host = await api.create_host()

    assert host.provider == "aws"
    assert host.private_key == pem


@respx.mock
async def test_get_host_returns_none_private_key_after_create(api: SandboxAPI):
    """drukbox doesn't persist the key, so a subsequent GET should
    return None regardless of what was returned at create time."""

    payload = _host_payload(private_key=None)
    respx.get(f"{BASE_URL}/hosts/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload),
    )

    host = await api.get_host(payload["id"])

    assert host.private_key is None


@respx.mock
async def test_create_template_posts_required_payload_and_returns_building_record(
    api: SandboxAPI,
):
    payload = _template_payload()
    route = respx.post(f"{BASE_URL}/templates").mock(
        return_value=httpx.Response(202, json=payload),
    )

    template = await api.create_template(setup_script="apt-get install -y ripgrep")

    sent = route.calls.last.request
    assert sent.headers["Authorization"] == "Bearer t-test"
    assert sent.headers["Accept"] == "application/json"
    body = sent.content.decode()
    assert '"setup_script":"apt-get install -y ripgrep"' in body
    assert "provider" not in body
    assert "base_image" not in body
    assert "label" not in body
    assert template.id == payload["id"]
    assert template.status == "building"
    assert template.image == ""
    assert template.last_used_at is None


@respx.mock
async def test_get_template_returns_parsed_template(api: SandboxAPI):
    payload = _template_payload(
        status="available",
        image="derived:image",
        last_used_at="2026-08-24T12:30:00+00:00",
    )
    respx.get(f"{BASE_URL}/templates/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload),
    )

    template = await api.get_template(payload["id"])

    assert template.status == "available"
    assert template.image == "derived:image"
    assert template.last_used_at == payload["last_used_at"]
    assert template.build_step == ""


@respx.mock
async def test_get_template_carries_the_build_step(api: SandboxAPI):
    payload = _template_payload(build_step="running setup script: Installing nodejs")
    respx.get(f"{BASE_URL}/templates/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload),
    )

    template = await api.get_template(payload["id"])

    assert template.build_step == "running setup script: Installing nodejs"


@respx.mock
async def test_list_templates_parses_records_in_service_order(api: SandboxAPI):
    payloads = [
        _template_payload(label="newest"),
        _template_payload(label="older"),
    ]
    respx.get(f"{BASE_URL}/templates").mock(
        return_value=httpx.Response(200, json=payloads),
    )

    templates = await api.list_templates()

    assert [template.id for template in templates] == [payload["id"] for payload in payloads]
    assert [template.label for template in templates] == ["newest", "older"]


@respx.mock
async def test_delete_template_swallows_204(api: SandboxAPI):
    template_id = uuid4()
    route = respx.delete(f"{BASE_URL}/templates/{template_id}").mock(
        return_value=httpx.Response(204),
    )

    await api.delete_template(template_id)

    assert route.called


@respx.mock
async def test_delete_template_409_while_building(api: SandboxAPI):
    template_id = uuid4()
    respx.delete(f"{BASE_URL}/templates/{template_id}").mock(
        return_value=httpx.Response(
            409,
            json={"detail": "TEMPLATE_STATE: template is still building"},
        ),
    )

    with pytest.raises(SandboxConflictError, match="TEMPLATE_STATE"):
        await api.delete_template(template_id)


@respx.mock
async def test_401_raises_sandbox_auth_error(api: SandboxAPI):
    respx.get(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(401, json={"detail": "bad token"}),
    )

    with pytest.raises(SandboxAuthError, match="bad token"):
        await api.list_hosts()


@respx.mock
async def test_403_raises_sandbox_auth_error(api: SandboxAPI):
    """403 and 401 are both classified as auth; callers shouldn't have
    to care about the distinction — both mean "fix your credentials"."""

    respx.get(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(403, json={"detail": "forbidden"}),
    )

    with pytest.raises(SandboxAuthError):
        await api.list_hosts()


@respx.mock
async def test_404_raises_sandbox_not_found_error(api: SandboxAPI):
    host_id = uuid4()
    respx.get(f"{BASE_URL}/hosts/{host_id}").mock(
        return_value=httpx.Response(404, json={"detail": "host gone"}),
    )

    with pytest.raises(SandboxNotFoundError, match="host gone"):
        await api.get_host(host_id)


@respx.mock
async def test_409_raises_sandbox_conflict_error(api: SandboxAPI):
    host_id = uuid4()
    respx.delete(f"{BASE_URL}/hosts/{host_id}").mock(
        return_value=httpx.Response(409, json={"detail": "host is still provisioning"}),
    )

    with pytest.raises(SandboxConflictError, match="host is still provisioning") as conflict:
        await api.delete_host(host_id)
    assert conflict.value.error_code is None


@respx.mock
async def test_422_raises_sandbox_validation_error(api: SandboxAPI):
    # FastAPI's 422 detail is a list of error dicts; the SDK flattens it to a
    # readable line and raises the dedicated validation error (don't-retry).
    respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(
            422,
            json={
                "detail": [
                    {
                        "loc": ["body", "env"],
                        "msg": "env keys must be valid environment variable names: FOO BAR",
                    }
                ]
            },
        ),
    )

    with pytest.raises(SandboxValidationError, match="env keys must be valid"):
        await api.create_host(env={"FOO BAR": "x"})


@respx.mock
async def test_422_string_detail_raises_sandbox_validation_error(api: SandboxAPI):
    # Drukbox answers a refused secret with the issuer's reason as a plain string.
    respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(
            422,
            json={"detail": "GitHub App not installed for acme", "error_code": "SECRET_REFUSED"},
        ),
    )

    with pytest.raises(SandboxValidationError, match=r"^GitHub App not installed for acme$"):
        await api.create_host()


@respx.mock
async def test_500_raises_sandbox_response_error(api: SandboxAPI):
    respx.get(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(500, json={"detail": "boom"}),
    )

    with pytest.raises(SandboxResponseError, match="boom"):
        await api.list_hosts()


@respx.mock
async def test_502_raises_sandbox_provisioning_error(api: SandboxAPI):
    """The service maps inline provisioning failures to 502; the SDK
    surfaces them as a dedicated error so callers can distinguish
    "provisioning broke" from generic server faults."""

    respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(
            502,
            json={"detail": "ssh-keyscan never returned host keys"},
        ),
    )

    with pytest.raises(SandboxProvisioningError, match="ssh-keyscan"):
        await api.create_host()


@respx.mock
async def test_transport_error_raises_sandbox_unavailable_error(api: SandboxAPI):
    """Network-level failure (DNS, connection refused, TLS) — wrapped as
    SandboxUnavailableError so callers can distinguish "service can't be
    reached, retry with backoff" from "service responded with a refusal"."""

    respx.get(f"{BASE_URL}/hosts").mock(side_effect=httpx.ConnectError("nope"))

    with pytest.raises(SandboxUnavailableError, match="transport failed"):
        await api.list_hosts()


@respx.mock
async def test_503_raises_sandbox_unavailable_error(api: SandboxAPI):
    """A 503 from the service (host teardown failed, dependency outage)
    is the service's own "I'm broken, try again later" signal — same
    semantics as a transport failure on the caller's side."""

    respx.get(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(503, json={"detail": "host teardown could not be completed"}),
    )

    with pytest.raises(SandboxUnavailableError, match="host teardown"):
        await api.list_hosts()


@respx.mock
async def test_capacity_503_raises_sandbox_capacity_error(api: SandboxAPI):
    """A 503 with error_code CAPACITY is a host-limit refusal, not an
    outage. It stays a SandboxUnavailableError so existing retries keep
    working, and carries the service's Retry-After in seconds."""

    respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(
            503,
            json={"detail": "provider 'exe' is at its host limit", "error_code": "CAPACITY"},
            headers={"Retry-After": "30"},
        ),
    )

    with pytest.raises(SandboxCapacityError, match="host limit") as exc_info:
        await api.create_host()

    assert isinstance(exc_info.value, SandboxUnavailableError)
    assert exc_info.value.retry_after == 30


@respx.mock
async def test_provider_unavailable_503_raises_sandbox_provider_unavailable_error(
    api: SandboxAPI,
):
    respx.post(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(
            503,
            json={
                "detail": "exe.dev API request failed with status 502",
                "error_code": "PROVIDER_UNAVAILABLE",
            },
            headers={"Retry-After": "30"},
        ),
    )

    with pytest.raises(SandboxProviderUnavailableError) as exc_info:
        await api.create_host()

    assert exc_info.value.retry_after == 30


@respx.mock
async def test_non_json_body_raises_sandbox_response_error(api: SandboxAPI):
    respx.get(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(200, text="<html>oops</html>"),
    )

    with pytest.raises(SandboxResponseError, match="non-JSON"):
        await api.list_hosts()


@respx.mock
async def test_error_detail_absent_uses_fallback_message(api: SandboxAPI):
    """The service contract returns ``{"detail": "..."}`` on errors but
    we shouldn't crash if a different shape arrives — fall back to a
    generic message rather than KeyError-ing on the caller."""

    respx.get(f"{BASE_URL}/hosts").mock(
        return_value=httpx.Response(500, json={"unexpected": "shape"}),
    )

    with pytest.raises(SandboxResponseError):
        await api.list_hosts()


@respx.mock
async def test_aclose_drops_client_and_is_idempotent(api: SandboxAPI):
    respx.get(f"{BASE_URL}/hosts").mock(return_value=httpx.Response(200, json=[]))
    await api.list_hosts()
    assert api._client is not None

    await api.aclose()
    assert api._client is None

    # Second close is a no-op (no AttributeError, no double-close).
    await api.aclose()


def test_cross_loop_reuse_rebinds_client_without_crashing():
    """The httpx ``AsyncClient`` is loop-bound. Reusing the same SDK
    instance across two ``asyncio.run`` invocations (the closest
    stand-in for two distinct event-loop lifetimes against one module-
    level SDK instance) should rebind instead of erroring.

    The pre-fix behaviour was a ``RuntimeError("Event loop is closed")``
    or ``Loop attached to a different loop`` on the second call — that
    not raising is the whole point. As a secondary check we capture
    the bound loop reference and assert they differ across the two
    runs.
    """

    sandbox = SandboxAPI(base_url=BASE_URL, token="t", timeout=5.0)
    bound_loops: list[asyncio.AbstractEventLoop] = []

    async def use_it() -> None:
        with respx.mock() as mock:
            mock.get(f"{BASE_URL}/hosts").mock(
                return_value=httpx.Response(200, json=[]),
            )
            await sandbox.list_hosts()
            assert sandbox._client_loop is not None
            bound_loops.append(sandbox._client_loop)

    asyncio.run(use_it())
    asyncio.run(use_it())

    # Two distinct loop objects — the SDK rebound on the second
    # invocation rather than reusing a stale (closed) loop.
    assert bound_loops[0] is not bound_loops[1]


def test_from_env_reads_prefixed_vars(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SANDBOX_SERVICE_URL", "https://from-env.test")
    monkeypatch.setenv("SANDBOX_SERVICE_TOKEN", "env-token")
    monkeypatch.setenv("SANDBOX_SERVICE_TIMEOUT", "60")

    sandbox = SandboxAPI.from_env()

    assert sandbox.base_url == "https://from-env.test"
    assert sandbox.token == "env-token"
    assert sandbox.timeout == 60.0


def test_from_env_supports_custom_prefix(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CUSTOM_SERVICE_URL", "https://custom.test")
    monkeypatch.setenv("CUSTOM_SERVICE_TOKEN", "x")

    sandbox = SandboxAPI.from_env(prefix="CUSTOM_")

    assert sandbox.base_url == "https://custom.test"
    assert sandbox.timeout == 300.0  # default when unset


def test_from_env_strips_trailing_slash_via_constructor(
    monkeypatch: pytest.MonkeyPatch,
):
    """``base_url`` should be normalized so concatenation with ``/hosts``
    doesn't yield ``//hosts``. The constructor strips, not the env
    reader — covered here because that's the most common entry point."""

    monkeypatch.setenv("SANDBOX_SERVICE_URL", "https://trailing.test/")
    monkeypatch.setenv("SANDBOX_SERVICE_TOKEN", "x")

    sandbox = SandboxAPI.from_env()

    assert sandbox.base_url == "https://trailing.test"


@respx.mock
async def test_doctor_reads_tailscale_enabled_from_an_older_drukbox(api: SandboxAPI):
    payload = _doctor_payload()
    payload["tailscale_enabled"] = payload.pop("tailnet")
    respx.get(f"{BASE_URL}/doctor").mock(return_value=httpx.Response(200, json=payload))

    report = await api.doctor()

    assert report.tailnet is True


@respx.mock
async def test_doctor_parses_report_and_checks(api: SandboxAPI):
    route = respx.get(f"{BASE_URL}/doctor").mock(
        return_value=httpx.Response(200, json=_doctor_payload()),
    )

    report = await api.doctor()

    assert route.called
    assert route.calls.last.request.headers["Authorization"] == "Bearer t-test"
    assert report.ok is True
    assert report.active_provider == "aws"
    assert report.tailnet is True
    assert [check.name for check in report.checks] == ["db", "provider", "tailscale"]
    provider = next(check for check in report.checks if check.name == "provider")
    assert provider.status == "ok"
    assert provider.latency_ms == 142
    assert provider.hint is None


@respx.mock
async def test_doctor_surfaces_failure_with_hint(api: SandboxAPI):
    """A failed probe round-trips status, detail, and the remediation hint;
    the HTTP status is still 200, so callers branch on report.ok."""

    payload = _doctor_payload(
        ok=False,
        checks=[
            {
                "name": "db",
                "status": "ok",
                "detail": "select 1 -> 1",
                "latency_ms": 2,
                "hint": None,
            },
            {
                "name": "tailscale",
                "status": "fail",
                "detail": "Tailscale API authentication failed",
                "latency_ms": 380,
                "hint": "check_tailscale_oauth_and_api_reachability",
            },
        ],
    )
    respx.get(f"{BASE_URL}/doctor").mock(return_value=httpx.Response(200, json=payload))

    report = await api.doctor()

    assert report.ok is False
    failed = next(check for check in report.checks if check.status == "fail")
    assert failed.name == "tailscale"
    assert failed.detail == "Tailscale API authentication failed"
    assert failed.hint == "check_tailscale_oauth_and_api_reachability"


@respx.mock
async def test_doctor_401_raises_sandbox_auth_error(api: SandboxAPI):
    """Doctor is service-token only; a bad token raises like every other call."""

    respx.get(f"{BASE_URL}/doctor").mock(
        return_value=httpx.Response(401, json={"detail": "service token required"}),
    )

    with pytest.raises(SandboxAuthError, match="service token required"):
        await api.doctor()


@respx.mock
async def test_create_http_proxy_posts_payload_and_returns_record(api: SandboxAPI):
    route = respx.post(f"{BASE_URL}/http-proxies").mock(
        return_value=httpx.Response(201, json={"name": "gh", "status": "created"}),
    )

    proxy = await api.create_http_proxy(
        name="gh",
        target="https://api.github.com",
        headers={"Authorization": "Bearer x"},
    )

    body = route.calls.last.request.content.decode()
    assert route.calls.last.request.headers["Authorization"] == "Bearer t-test"
    assert '"name":"gh"' in body
    assert '"target":"https://api.github.com"' in body
    assert '"headers":{"Authorization":"Bearer x"}' in body
    assert proxy == HTTPProxy(name="gh", status="created")


@respx.mock
async def test_create_http_proxy_409_raises_conflict(api: SandboxAPI):
    respx.post(f"{BASE_URL}/http-proxies").mock(
        return_value=httpx.Response(409, json={"detail": "http proxy already exists"}),
    )

    with pytest.raises(SandboxConflictError, match="already exists"):
        await api.create_http_proxy(name="gh", target="https://api.github.com", headers={"X": "y"})


@respx.mock
async def test_create_http_proxy_422_raises_validation(api: SandboxAPI):
    """A target carrying a path is rejected server-side; the SDK surfaces
    it as the don't-retry validation error."""

    respx.post(f"{BASE_URL}/http-proxies").mock(
        return_value=httpx.Response(
            422,
            json={"detail": [{"msg": "target URL must not contain a path"}]},
        ),
    )

    with pytest.raises(SandboxValidationError, match="must not contain a path"):
        await api.create_http_proxy(
            name="gh", target="https://api.github.com/v3", headers={"X": "y"}
        )


@respx.mock
async def test_delete_http_proxy_swallows_204(api: SandboxAPI):
    respx.delete(f"{BASE_URL}/http-proxies/gh").mock(return_value=httpx.Response(204))

    await api.delete_http_proxy("gh")


@respx.mock
async def test_delete_http_proxy_404_raises_not_found(api: SandboxAPI):
    respx.delete(f"{BASE_URL}/http-proxies/gh").mock(
        return_value=httpx.Response(404, json={"detail": "http proxy not found"}),
    )

    with pytest.raises(SandboxNotFoundError, match="not found"):
        await api.delete_http_proxy("gh")


@respx.mock
async def test_attach_http_proxy_returns_attachment(api: SandboxAPI):
    host_id = uuid4()
    route = respx.post(f"{BASE_URL}/http-proxies/gh/hosts/{host_id}").mock(
        return_value=httpx.Response(
            200, json={"name": "gh", "host_id": str(host_id), "status": "attached"}
        ),
    )

    attachment = await api.attach_http_proxy("gh", host_id)

    assert route.called
    assert attachment == HTTPProxyAttachment(name="gh", host_id=str(host_id), status="attached")


@respx.mock
async def test_attach_http_proxy_409_when_host_has_no_vm(api: SandboxAPI):
    """Attaching to a host that isn't bootstrapping/active is a state
    conflict, not a validation error."""

    host_id = uuid4()
    respx.post(f"{BASE_URL}/http-proxies/gh/hosts/{host_id}").mock(
        return_value=httpx.Response(409, json={"detail": "host does not have a backing VM"}),
    )

    with pytest.raises(SandboxConflictError, match="backing VM"):
        await api.attach_http_proxy("gh", host_id)


@respx.mock
async def test_detach_http_proxy_swallows_204(api: SandboxAPI):
    host_id = uuid4()
    respx.delete(f"{BASE_URL}/http-proxies/gh/hosts/{host_id}").mock(
        return_value=httpx.Response(204),
    )

    await api.detach_http_proxy("gh", host_id)
