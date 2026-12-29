# drukbox-python-sdk

Async Python client for the [Drukbox] host API.

The SDK builds reusable sandbox templates, provisions sandbox VMs, reads host
state, deletes hosts and templates, and returns the SSH connection details a
caller needs. It speaks HTTP only: SSH sessions, file transfer, command
execution, and retry orchestration belong in the caller.

## Install

```bash
pip install drukbox-python-sdk
uv add drukbox-python-sdk
```

## Usage

```python
from drukbox_sdk import SandboxAPI

sandbox = SandboxAPI(
    base_url="https://sandbox.internal.ts.net",
    token="...",
)

try:
    host = await sandbox.create_host(
        image="ghcr.io/drukbox/sandbox:abc123",
        env={"FOO": "bar"},
        idempotency_key="agent-run-42",
    )
    # Dial whichever reachable address fits your network: host.external_ssh_host
    # for the provider's public path (may be empty when the service runs an
    # AWS-with-Tailscale-on deployment) or host.internal_ssh_host for the
    # tailnet MagicDNS name (only when Tailscale is enabled). Use host.known_hosts
    # for SSH host-key verification. If the provider mints a per-VM keypair
    # (AWS with Tailscale off), host.private_key carries the private half —
    # returned exactly once at create time; subsequent get_host returns None.
finally:
    await sandbox.delete_host(host.id)
    await sandbox.aclose()
```

`create_host` blocks until the host is `active` — typically ~10–30s, up to a
few minutes worst case. The SDK's default `timeout` (300s) covers this. Pass
an `idempotency_key` for retry safety: a retry with the same key after a
successful provision returns the original host instead of creating a duplicate.
A provider at its host limit raises `SandboxCapacityError`, and a provider
that is unavailable for a moment raises `SandboxProviderUnavailableError`. Both
are a `SandboxUnavailableError` whose `retry_after` gives the seconds to wait.

`SandboxAPI.from_env(prefix="SANDBOX_")` reads
`SANDBOX_SERVICE_URL`, `SANDBOX_SERVICE_TOKEN`, and optional
`SANDBOX_SERVICE_TIMEOUT`.

## Contract

Public exports live in `drukbox_sdk`:

- `SandboxAPI`
- `SandboxHost`
- `DeletedSandboxHost`
- `SandboxTemplate`
- `Secret`
- `Issuer`
- `Service` and `PublishedService`
- `ServiceAccount`
- `DoctorReport` and `DoctorCheck`
- `HTTPProxy` and `HTTPProxyAttachment`
- `SandboxAPIError` and typed subclasses for auth, not found, conflict,
  provisioning, validation, and unclassified response errors
- `SandboxUnavailableError` and its subclasses `SandboxCapacityError` and
  `SandboxProviderUnavailableError`

Supported host operations:

- `create_host`
- `get_host`
- `get_service`
- `attach`
- `list_hosts`
- `list_deleted_hosts`
- `renew_host`
- `delete_host`
- `add_secrets`
- `refresh_secret`
- `doctor`
- `aclose`

`create_host` supports the service's optional `image`, `env`, `expires_at`,
`permanent`, `provider`, `instance_type`, `disk_gb`, `cpu`, `memory_gb`, `egress`, `template`,
`secrets`, `accepts_secrets`, `service`, `labels`, and `Idempotency-Key` inputs. `instance_type` (provider-native size, e.g.
`t3.xlarge` / `cx33`) and `disk_gb` pin the VM shape; omit either for the
provider default. `cpu` (vCPUs) and `memory_gb` size the VM by what it needs, on a
provider that can. `egress="public"` keeps the host to public addresses, on the
docker provider only. Omit `expires_at` for the default lease, pass a datetime for
an explicit expiry, or pass `permanent=True` for a never-reaped host.
`template` accepts a template ID. An explicit `image` wins over it.

`labels` are up to 16 pairs of strings, each at most 255 characters, that say
what the host is for. The service keeps the record of a deleted host for its
`HOST_DELETED_RETENTION_DAYS`, 30 by default.
`list_deleted_hosts(since=..., until=...)` returns the hosts deleted in that
window, each with its labels, its size, and when it was created, activated,
claimed, and deleted. With an admin key the list also has each warm host that
nobody claimed. These have no `service_account`.

Both need a Drukbox that has `GET /hosts/deleted`. An older Drukbox ignores
`labels`, and `list_deleted_hosts` raises `SandboxValidationError` there.

`secrets` gives the box credentials it never sees. Each entry is a `Secret`,
a value the caller holds, or an `Issuer`, a URL Drukbox fetches the value
from. The box gets a placeholder per entry in the service's variable, and the
Drukbox swaps it on the way out. A custom service names its `host` and
`auth_variable`:

```python
from drukbox_sdk import Issuer, Secret

host = await sandbox.create_host(
    secrets={
        "anthropic": Issuer(
            "https://mint.example/box-1/anthropic",
            headers={"Authorization": "Bearer ..."},
            refresh="1h",
        ),
        "openai": Secret("sk-..."),
        "acme": Secret("ak_...", host="api.acme.test", auth_variable="ACME_TOKEN"),
    },
)
```

The response carries no secret. A service name Drukbox does not know raises
`SandboxValidationError`. A deployment without the secrets proxy raises
`SandboxConflictError`.

A host made with `accepts_secrets=True` can get more secrets while it runs.
`add_secrets` returns the placeholder of each name, and the caller carries it to
the code in the host. The service returns a placeholder once: when the answer is
lost, add the secret under a new name. The `error_code` of a
`SandboxConflictError` tells `SECRET_EXISTS` from `SECRETS_NOT_ACCEPTED` and
`HOST_STATE`.

```python
placeholders = await sandbox.add_secrets(host.id, {"openai": Secret("sk-...")})
```

`service` makes a host that runs one command with an HTTP port and has no SSH.
It needs an `image`, and only the docker provider offers it. `get_service`
returns the address where the port is published:

```python
from drukbox_sdk import Service

host = await sandbox.create_host(
    image="ghcr.io/example/app:1.2.0",
    service=Service(
        command=["app", "serve", "--host", "0.0.0.0", "--port", "8000"],
        port=8000,
        health_path="/health",
    ),
)
service = await sandbox.get_service(host.id)
url = f"http://{service.http_host}:{service.http_port}"
```

`accepts_secrets` and `service` need a Drukbox that has
`GET /hosts/{id}/service`. An older Drukbox ignores them and makes a normal
sandbox, and `get_service` and `add_secrets` raise `SandboxNotFoundError` there.

`renew_host` extends a host's lease via `POST /hosts/{id}/renew`. Omit
`expires_at` to extend by the service's default TTL; renewal never makes a host
permanent.

`SandboxHost.service_account` names the service account that created or
claimed the host, `admin` for an admin key, or `None` for an unclaimed warm
host.

`refresh_secret` makes the service forget the current value of one secret on
a host and fetch a new one from its issuer. A static secret raises
`SandboxConflictError`; an issuer or exchange that did not answer raises
`SandboxUnavailableError`.

Supported service account operations, admin key only:

- `create_service_account`
- `remove_service_account`

`create_service_account` returns a `ServiceAccount` with the token the
service hands out once. Store it. `remove_service_account` revokes it on the
next request.

Supported template operations:

- `create_template`
- `get_template`
- `list_templates`
- `delete_template`

`create_template` returns immediately with a `building` record. Poll
`get_template` until the status is `available` or `failed`. While it builds,
`build_step` names the step the build is in. A failed record keeps that step
and carries the reason in `last_error`.

Supported HTTP-proxy operations:

- `create_http_proxy`
- `delete_http_proxy`
- `attach_http_proxy`
- `detach_http_proxy`

HTTP proxies are account-bound exe.dev resources, not host state — deleting a
host does not remove proxies fronting it. `create_http_proxy` takes an
origin-only `target` (scheme + host, no path/query/fragment/credentials) and at
least one `headers` entry; `attach_http_proxy` / `detach_http_proxy` point a
proxy at a host's backing VM (the host must be `bootstrapping` or `active`).

`doctor` fetches `GET /doctor` — read-only dependency health. The service
runs one cheap, non-mutating probe per dependency (database, active VM
provider, secrets exchange, Tailscale when enabled) and always responds 200,
so callers branch
on `DoctorReport.ok` rather than the HTTP status. A failed `DoctorCheck`
carries a stable `hint` slug for remediation.

The SDK does not mint Tailscale auth keys, manage ACLs, establish SSH,
provision Linux users, transfer files, or run remote commands.

## Development

```bash
uv sync
uv run ruff check
uv run ruff format --check
uv run pyright
uv run pytest
```

Tests use `respx` to fake the Drukbox HTTP API. They do not need a
real network, VM provider, or Drukbox service.

[Drukbox]: https://github.com/czpython/drukbox
