"""Async HTTP client for Drukbox.

The service is the canonical owner of host provisioning, Tailscale
auth-key minting and device discovery, exe.dev VM lifecycle, and host
teardown. This SDK is a thin wrapper around its HTTP API; everything
that needs to happen *inside* a provisioned VM (SSH, file transfer,
command execution) is the caller's responsibility — the SDK hands back
the host record with ``external_ssh_host`` / ``external_ssh_port`` /
``internal_ssh_host`` / ``known_hosts`` and stops there.

Usage::

    from drukbox_sdk import SandboxAPI

    sandbox = SandboxAPI(
        base_url="https://sandbox.internal.ts.net",
        token="...",
    )
    try:
        host = await sandbox.create_host(
            image="ghcr.io/.../sandbox:abc123",
            idempotency_key="agent-run-42",
        )
        # ... use host.external_ssh_host etc. with asyncssh ...
    finally:
        await sandbox.delete_host(host.id)
        await sandbox.aclose()

Templates bake a setup script into a reusable image; hosts fork from it::

    template = await sandbox.create_template(setup_script=script)
    while template.status == "building":
        template = await sandbox.get_template(template.id)
    host = await sandbox.create_host(template=template.id)

For env-backed config use :meth:`SandboxAPI.from_env`.
"""

import asyncio
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Self

import httpx

from .exceptions import (
    SandboxAuthError,
    SandboxCapacityError,
    SandboxConflictError,
    SandboxNotFoundError,
    SandboxProviderUnavailableError,
    SandboxProvisioningError,
    SandboxResponseError,
    SandboxUnavailableError,
    SandboxValidationError,
)

# Explicit pool budget. The httpx defaults (100 / 20) are plenty for
# the SDK's traffic shape (a handful of provisioning calls per agent
# run), but keeping the values visible at the import site means a
# future bump in concurrency does not silently exhaust the pool.
_SANDBOX_HTTP_LIMITS = httpx.Limits(
    max_connections=20,
    max_keepalive_connections=5,
)


@dataclass(frozen=True)
class SandboxHost:
    """Snapshot of a provisioned host as returned by the service.

    The shape mirrors the Drukbox ``Host`` schema. Either reachable
    address may be empty/None depending on the provider and deployment:
    ``external_ssh_host`` carries the provider's public path (always
    populated by exe.dev; empty for an AWS host with Tailscale on);
    ``internal_ssh_host`` carries the tailnet MagicDNS form, populated
    only when the service runs with Tailscale enabled. The internal
    path is always reached on port 22 by Tailscale convention, so
    there is no ``internal_ssh_port``. Callers pick whichever path
    they can reach and dial it themselves — this SDK doesn't speak SSH.

    ``private_key`` carries per-VM SSH private key material returned
    exactly once at create time, when the provider mints fresh material
    per instance (AWS with Tailscale off). Providers that use a
    different SSH auth model (exe.dev's edge proxy, Tailscale ACLs
    via tailscaled-SSH) return None here. A later ``get_host`` call
    always returns None — the key is not persisted server-side.

    ``service_account`` names the service account that created or claimed
    the host, ``"admin"`` for an admin key, or None for an unclaimed warm
    host.

    ``egress`` is ``"all"`` or ``"public"``: where the host's network reaches.
    """

    id: str
    name: str
    service_account: str | None
    status: str
    provider: str
    image: str
    instance_type: str | None
    disk_gb: int | None
    egress: str
    external_ssh_host: str
    external_ssh_port: int
    ssh_username: str
    internal_ssh_host: str | None
    known_hosts: str
    tailscale_device_id: str | None
    private_key: str | None
    last_error: str
    created_at: str
    updated_at: str
    activated_at: str | None
    expires_at: str | None


@dataclass(frozen=True)
class DeletedSandboxHost:
    """What a deleted host was and how long it ran.

    ``labels`` are the pairs that ``create_host`` gave. ``claimed_at`` is
    when a service account took the host from the warm pool, or None for a
    host that Drukbox made for its caller. A warm host that nobody claimed
    has no ``service_account`` and no ``claimed_at``, and only an admin key
    lists it. The service keeps the record for its
    ``HOST_DELETED_RETENTION_DAYS``, 30 by default, after the delete.
    """

    id: str
    service_account: str | None
    provider: str
    labels: dict[str, str]
    instance_type: str | None
    cpu: int | None
    memory_gb: int | None
    created_at: str
    activated_at: str | None
    claimed_at: str | None
    deleted_at: str


@dataclass(frozen=True, kw_only=True)
class _Service:
    """The custom service fields of a secret. None is unset. An empty
    ``auth_prefix`` is set, and Drukbox reads it as no prefix."""

    host: str | None = None
    auth_variable: str | None = None
    auth_header: str | None = None
    auth_prefix: str | None = None

    def get_service(self) -> dict[str, Any]:
        fields = {
            "host": self.host,
            "auth_variable": self.auth_variable,
            "auth_header": self.auth_header,
            "auth_prefix": self.auth_prefix,
        }
        return {name: value for name, value in fields.items() if value is not None}


@dataclass(frozen=True)
class Secret(_Service):
    """A credential the caller holds."""

    value: str = field(repr=False)

    def entry(self) -> dict[str, Any]:
        return {**self.get_service(), "value": self.value}


@dataclass(frozen=True)
class Issuer(_Service):
    """A credential Drukbox fetches from ``url`` with ``headers``, and again
    every ``refresh`` when the answer carries no ``expires_at``."""

    url: str
    headers: dict[str, str] = field(repr=False)
    refresh: str

    def entry(self) -> dict[str, Any]:
        issuer = {"url": self.url, "headers": dict(self.headers), "refresh": self.refresh}
        return {**self.get_service(), "issuer": issuer}


@dataclass(frozen=True)
class Service:
    """The one command that a host runs in place of sshd, and its HTTP port.

    ``command`` replaces the command of the image, and listens on ``port`` on
    all addresses of the container. The host is ``active`` when a GET to
    ``health_path`` answers 200.
    """

    command: list[str]
    port: int
    health_path: str


@dataclass(frozen=True)
class PublishedService(Service):
    """The service of a host, and the address where its port is published.

    ``http_host`` and ``http_port`` are None for a host that has no VM yet.
    """

    http_host: str | None
    http_port: int | None


@dataclass(frozen=True)
class SandboxTemplate:
    """Snapshot of a reusable sandbox template as returned by the service.

    ``status`` moves from ``"building"`` to ``"available"`` or
    ``"failed"``. While the build runs, ``image`` is empty and
    ``build_step`` names the step the build is in. A failed build keeps
    the step it failed in and carries its reason in ``last_error``.
    ``build_step`` is empty from a service that does not send it. The
    record has no ``setup_script`` because the service never echoes it
    back.
    """

    id: str
    provider: str
    base_image: str
    setup_script_hash: str
    label: str
    image: str
    status: str
    last_error: str
    created_at: str
    updated_at: str
    last_used_at: str | None
    build_step: str = ""


@dataclass(frozen=True)
class DoctorCheck:
    """One dependency probe. ``hint`` is a remediation slug, set only on failures."""

    name: str
    status: str
    detail: str | None
    latency_ms: int | None
    hint: str | None


@dataclass(frozen=True)
class DoctorReport:
    """Health snapshot. The HTTP status is always 200 — branch on ``ok``."""

    ok: bool
    active_provider: str
    # Whether the active provider's hosts join the tailnet.
    tailnet: bool
    checks: list[DoctorCheck]


@dataclass(frozen=True)
class ServiceAccount:
    """A name the service knows a caller by, and the token that caller
    presents. The service returns the token once, at creation."""

    name: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class HTTPProxy:
    """An account-bound HTTP proxy as returned by the service.

    ``status`` echoes the lifecycle step the call reached
    (``"created"``). Proxies are account resources, not host state:
    deleting a host they front does not remove them.
    """

    name: str
    status: str


@dataclass(frozen=True)
class HTTPProxyAttachment:
    """The result of pointing an HTTP proxy at a host's backing VM.

    ``host_id`` is the string UUID of the attached host; ``status``
    echoes the step reached (``"attached"``).
    """

    name: str
    host_id: str
    status: str


class SandboxAPI:
    """Async client for Drukbox.

    Construct one per process (or one per consuming subsystem) and
    reuse it. The internal ``httpx.AsyncClient`` is loop-aware: if the
    client gets used from a different event loop than the one it was
    created on (e.g. an ASGI request handler vs. a CLI command vs. a
    cron job all using the same SDK instance via module-level state),
    it transparently rebinds to the running loop on next use. This is
    a known foot-gun with long-lived ``httpx.AsyncClient`` instances;
    we handle it here so callers don't have to.

    Always call :meth:`aclose` during graceful shutdown.
    """

    def __init__(self, *, base_url: str, token: str, timeout: float = 300.0) -> None:
        # The default covers the worst-case server-side budget for inline
        # `POST /hosts`: Tailscale device discovery (~180s) + ssh-keyscan
        # retries (~30s) + provider + network jitter. A tighter timeout that
        # fires while the server is still provisioning leaves an orphan VM
        # on the provider side until the janitor reaps it.
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None
        # The bound event loop is recorded the first time a client is
        # created. httpx clients are tied to the loop they were
        # instantiated on; reusing one across loops raises at request
        # time. Track the loop here so cross-loop reuse rebinds
        # instead of crashing.
        self._client_loop: asyncio.AbstractEventLoop | None = None
        # Concurrent first-callers can both observe ``self._client is
        # None`` and race to create two clients, leaking one. Serialize
        # the initialization path with a lazy-allocated lock.
        self._client_lock: asyncio.Lock | None = None

    @classmethod
    def from_env(cls, *, prefix: str = "SANDBOX_") -> Self:
        """Build from ``{prefix}SERVICE_URL`` / ``{prefix}SERVICE_TOKEN``
        / ``{prefix}SERVICE_TIMEOUT`` env vars.

        Convenience for callers that don't want to thread settings
        through their own config layer. The constructor stays the
        canonical entry point — this just reads the env once.
        """

        url = os.environ[f"{prefix}SERVICE_URL"]
        token = os.environ[f"{prefix}SERVICE_TOKEN"]
        timeout = float(os.environ.get(f"{prefix}SERVICE_TIMEOUT", "300"))
        return cls(base_url=url, token=token, timeout=timeout)

    async def create_host(
        self,
        *,
        accepts_secrets: bool = False,
        cpu: int | None = None,
        disk_gb: int | None = None,
        egress: str | None = None,
        env: dict[str, str] | None = None,
        expires_at: datetime | None = None,
        idempotency_key: str | None = None,
        image: str | None = None,
        instance_type: str | None = None,
        labels: dict[str, str] | None = None,
        memory_gb: int | None = None,
        permanent: bool = False,
        provider: str | None = None,
        secrets: dict[str, Secret | Issuer] | None = None,
        service: Service | None = None,
        template: uuid.UUID | str | None = None,
    ) -> SandboxHost:
        """Provision a new host.

        The service provisions inline; this call blocks until the host
        is ``active`` (~10-30s typical, up to a few minutes in the worst
        case). Raises :class:`SandboxProvisioningError` if the service
        reaches its own provisioning failure (502). Raises
        :class:`SandboxCapacityError` when the provider is at its host
        limit, and :class:`SandboxProviderUnavailableError` when it is
        unavailable for a moment: wait ``retry_after`` seconds and ask
        again. Raises :class:`SandboxUnavailableError` on transport
        failure, and :class:`SandboxResponseError` on an unexpected status.

        ``idempotency_key`` is sent as the service's ``Idempotency-Key``
        header. Useful for retry safety on flaky networks — a retry with
        the same key after a successful provision returns the original
        host instead of creating a duplicate.

        ``provider`` pins which VM provider serves the request; omit it to
        use the service default. An unknown provider raises
        :class:`SandboxResponseError` (the service rejects it with 400).

        ``template`` names a template by its ID, from
        :meth:`create_template` or :meth:`get_template`. An explicit
        ``image`` wins when you pass both. A template that is not
        ``available`` raises :class:`SandboxConflictError`. An unknown
        ID raises :class:`SandboxResponseError`.

        ``instance_type`` (provider-native size, e.g. ``t3.xlarge`` /
        ``cx33``) and ``disk_gb`` (root disk size) pin the VM shape; omit
        either to use the provider's configured default. A size the active
        provider can't serve raises :class:`SandboxResponseError` (400).

        ``cpu`` (vCPUs) and ``memory_gb`` size the VM by what it needs, not by a
        provider's name for it; omit either to use the provider's default. A
        provider that can't size a VM this way raises
        :class:`SandboxResponseError` (400). A size the provider's account
        does not allow fails the host: it goes to ``"error"`` with the reason
        in ``last_error``.

        ``egress="public"`` puts the host where it reaches public addresses
        only; omit it, or pass ``"all"``, for no limit. Only the docker
        provider offers it; another provider raises
        :class:`SandboxResponseError` (400).

        Lease: omit ``expires_at`` for the service's default lease, pass a
        ``datetime`` for an explicit expiry, or pass ``permanent=True`` for
        a host the janitor never reaps.

        ``secrets`` maps a service name to a :class:`Secret` or an
        :class:`Issuer`. The response carries no secret.

        ``accepts_secrets=True`` starts the host with the variables of the
        secrets proxy, with or without ``secrets``, so :meth:`add_secrets` can
        give it more while it runs.

        ``service`` makes a host that runs one command with an HTTP port and
        has no SSH. It needs an ``image``, and only the docker provider offers
        it; another provider raises :class:`SandboxResponseError` (400).
        :meth:`get_service` returns the address of the port. A service that
        does not get ready raises :class:`SandboxProvisioningError`.

        A Drukbox that has no ``GET /hosts/{id}/service`` ignores
        ``accepts_secrets`` and ``service``, and makes a normal sandbox.

        ``labels`` are up to 16 pairs of strings, each at most 255
        characters, that say what the host is for. The service stores them
        and reads none. :meth:`list_deleted_hosts` returns them, and the host
        record does not. A service that has no ``GET /hosts/deleted`` ignores
        them.
        """

        if expires_at and permanent:
            raise ValueError("a permanent host cannot carry an expires_at")

        payload: dict[str, Any] = {}
        if accepts_secrets:
            payload["accepts_secrets"] = True
        if cpu is not None:
            payload["cpu"] = cpu
        if disk_gb is not None:
            payload["disk_gb"] = disk_gb
        if egress is not None:
            payload["egress"] = egress
        if env is not None:
            payload["env"] = env
        if expires_at:
            payload["expires_at"] = expires_at.isoformat()
        if permanent:
            # An explicit null on the wire is the opt-out from expiry.
            payload["expires_at"] = None
        if image is not None:
            payload["image"] = image
        if instance_type is not None:
            payload["instance_type"] = instance_type
        if labels:
            payload["labels"] = labels
        if memory_gb is not None:
            payload["memory_gb"] = memory_gb
        if provider is not None:
            payload["provider"] = provider
        if secrets:
            payload["secrets"] = {name: entry.entry() for name, entry in secrets.items()}
        if service is not None:
            payload["service"] = asdict(service)
        if template is not None:
            payload["template"] = str(template)

        headers: dict[str, str] = {}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key

        data = await self._request("POST", "/hosts", json=payload, headers=headers)
        return SandboxHost(**data)

    async def get_host(self, host_id: uuid.UUID | str) -> SandboxHost:
        data = await self._request("GET", f"/hosts/{host_id}")
        return SandboxHost(**data)

    async def attach(self, host_id: uuid.UUID | str) -> SandboxHost:
        """Alias for :meth:`get_host` that reads better at call sites
        coming back to a host they provisioned in an earlier process.

        Same wire call; the rename only exists so a restart-resumption
        path doesn't have to start with ``get_host`` (which would read
        like "go discover a host" when the intent is "reattach to one
        I already know about").
        """

        return await self.get_host(host_id)

    async def get_service(self, host_id: uuid.UUID | str) -> PublishedService:
        """The service of a host, and the address where its port is published.

        Raises :class:`SandboxNotFoundError` for an unknown host and for a
        host that runs no service.
        """

        data = await self._request("GET", f"/hosts/{host_id}/service")
        return PublishedService(**data)

    async def list_hosts(self) -> list[SandboxHost]:
        data = await self._request("GET", "/hosts")
        return [SandboxHost(**item) for item in data]

    async def list_deleted_hosts(
        self, *, since: datetime, until: datetime
    ) -> list[DeletedSandboxHost]:
        """The hosts deleted at or after ``since`` and before ``until``, oldest
        first. Each time needs a timezone. A service account token lists only
        its own hosts.

        The service removes a record ``HOST_DELETED_RETENTION_DAYS`` after
        the delete, so a window that starts before that returns only the
        records that are left. A service that has no ``GET /hosts/deleted``
        answers with :class:`SandboxValidationError`.
        """

        data = await self._request(
            "GET",
            "/hosts/deleted",
            params={"since": since.isoformat(), "until": until.isoformat()},
        )
        return [DeletedSandboxHost(**item) for item in data]

    async def renew_host(
        self,
        host_id: uuid.UUID | str,
        *,
        expires_at: datetime | None = None,
    ) -> SandboxHost:
        """Extend a host's lease and return the updated record.

        Omit ``expires_at`` to extend by the service's default TTL from
        now; pass one to set an explicit future expiry. Renewal never
        makes a host permanent — that is a create-time choice.

        Raises :class:`SandboxNotFoundError` for an unknown host and
        :class:`SandboxConflictError` when the host is in a non-renewable
        state (still provisioning, errored, or an unclaimed pool host).
        """

        payload: dict[str, Any] = {}
        if expires_at is not None:
            payload["expires_at"] = expires_at.isoformat()
        data = await self._request("POST", f"/hosts/{host_id}/renew", json=payload)
        return SandboxHost(**data)

    async def delete_host(self, host_id: uuid.UUID | str) -> None:
        await self._request("DELETE", f"/hosts/{host_id}")

    async def add_secrets(
        self, host_id: uuid.UUID | str, secrets: dict[str, Secret | Issuer]
    ) -> dict[str, str]:
        """Add secrets to a running host and return the placeholder of each name.

        The host must be made with ``accepts_secrets=True``. Nothing changes
        in the host: the caller carries each placeholder to the code there.
        The service adds all the secrets or none.

        The service returns a placeholder once. When the answer is lost, add
        the secret again under a new name.

        Raises :class:`SandboxNotFoundError` for an unknown host, and
        :class:`SandboxConflictError` with the ``error_code``
        ``SECRETS_NOT_ACCEPTED`` for a host made without ``accepts_secrets``,
        ``SECRET_EXISTS`` for a name that the host already holds, and
        ``HOST_STATE`` for a host that is not ``active``.
        """

        payload = {"secrets": {name: entry.entry() for name, entry in secrets.items()}}
        return await self._request("POST", f"/hosts/{host_id}/secrets", json=payload)

    async def refresh_secret(self, host_id: uuid.UUID | str, service: str) -> None:
        """Make the service forget the current value of ``service`` on the
        host and fetch a new one from its issuer.

        Raises :class:`SandboxNotFoundError` for an unknown host or secret,
        :class:`SandboxConflictError` for a secret with a static value, and
        :class:`SandboxUnavailableError` when the exchange or the issuer did
        not answer.
        """

        await self._request("POST", f"/hosts/{host_id}/secrets/{service}/refresh")

    async def create_template(
        self,
        *,
        setup_script: str,
        provider: str | None = None,
        base_image: str | None = None,
        label: str | None = None,
    ) -> SandboxTemplate:
        """Start a template build.

        The service pulls the base image, then responds 202 with
        ``status="building"``. Poll :meth:`get_template` until the status
        becomes ``"available"`` or ``"failed"``. A failed record carries the
        reason in ``last_error``. A repeated post with the same provider,
        base image digest, and setup script returns the existing record. A
        ``"failed"`` record builds again and keeps its ``last_error`` until
        that build ends.
        """

        payload: dict[str, Any] = {"setup_script": setup_script}
        if provider is not None:
            payload["provider"] = provider
        if base_image is not None:
            payload["base_image"] = base_image
        if label is not None:
            payload["label"] = label

        data = await self._request("POST", "/templates", json=payload)
        return SandboxTemplate(**data)

    async def get_template(self, template_id: uuid.UUID | str) -> SandboxTemplate:
        """Fetch one template. Callers poll this after :meth:`create_template`."""

        data = await self._request("GET", f"/templates/{template_id}")
        return SandboxTemplate(**data)

    async def list_templates(self) -> list[SandboxTemplate]:
        """List templates newest first."""

        data = await self._request("GET", "/templates")
        return [SandboxTemplate(**item) for item in data]

    async def delete_template(self, template_id: uuid.UUID | str) -> None:
        """Delete a template.

        A template whose status is ``building`` raises
        :class:`SandboxConflictError`.
        """

        await self._request("DELETE", f"/templates/{template_id}")

    async def doctor(self) -> DoctorReport:
        """Fetch ``GET /doctor`` — read-only dependency health.

        Always responds 200; inspect :attr:`DoctorReport.ok`, not the HTTP
        status. Auth failures raise :class:`SandboxAuthError`.
        """

        data = await self._request("GET", "/doctor")
        return DoctorReport(
            ok=data["ok"],
            active_provider=data["active_provider"],
            # drukbox before "Join the tailnet per provider" sent tailscale_enabled.
            tailnet=data["tailnet"] if "tailnet" in data else data["tailscale_enabled"],
            checks=[DoctorCheck(**check) for check in data["checks"]],
        )

    async def create_service_account(self, name: str) -> ServiceAccount:
        """Create a service account and return its token.

        Only an admin key from the service's ``SERVICE_TOKENS`` may call
        this. A name that already exists raises
        :class:`SandboxConflictError`; an invalid name raises
        :class:`SandboxValidationError`.
        """

        data = await self._request("POST", "/service-accounts", json={"name": name})
        return ServiceAccount(**data)

    async def remove_service_account(self, name: str) -> None:
        """Revoke a service account's token and remove the account.

        An unknown name raises :class:`SandboxNotFoundError`; the ``admin``
        account raises :class:`SandboxConflictError`.
        """

        await self._request("DELETE", f"/service-accounts/{name}")

    async def create_http_proxy(
        self,
        *,
        name: str,
        target: str,
        headers: dict[str, str],
    ) -> HTTPProxy:
        """Create an account-bound HTTP proxy in front of ``target``.

        ``target`` must be an origin-only URL (scheme + host, no path,
        query, fragment, or credentials); ``headers`` must carry at least
        one entry. The service rejects a malformed target or empty headers
        with :class:`SandboxValidationError`; a name that already exists
        raises :class:`SandboxConflictError`.
        """

        payload: dict[str, Any] = {"name": name, "target": target, "headers": headers}
        data = await self._request("POST", "/http-proxies", json=payload)
        return HTTPProxy(**data)

    async def delete_http_proxy(self, name: str) -> None:
        """Delete an HTTP proxy by name. Unknown name raises
        :class:`SandboxNotFoundError`."""

        await self._request("DELETE", f"/http-proxies/{name}")

    async def attach_http_proxy(
        self,
        name: str,
        host_id: uuid.UUID | str,
    ) -> HTTPProxyAttachment:
        """Point proxy ``name`` at ``host_id``'s backing VM.

        The host must have a backing VM (``bootstrapping`` or ``active``);
        otherwise the service raises :class:`SandboxConflictError`. An
        unknown host or proxy raises :class:`SandboxNotFoundError`.
        """

        data = await self._request("POST", f"/http-proxies/{name}/hosts/{host_id}")
        return HTTPProxyAttachment(**data)

    async def detach_http_proxy(self, name: str, host_id: uuid.UUID | str) -> None:
        """Detach proxy ``name`` from ``host_id``. Unknown host or proxy
        raises :class:`SandboxNotFoundError`."""

        await self._request("DELETE", f"/http-proxies/{name}/hosts/{host_id}")

    async def aclose(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None
            self._client_loop = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        client = await self._get_client()
        request_headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if headers:
            request_headers.update(headers)

        try:
            response = await client.request(
                method,
                f"{self.base_url}{path}",
                json=json,
                params=params,
                headers=request_headers,
                timeout=self.timeout,
            )
        except httpx.RequestError as exc:
            raise SandboxUnavailableError(f"Sandbox service transport failed: {exc}") from exc

        if response.status_code == 204:
            return {}

        try:
            json_response = response.json()
        except ValueError as exc:
            raise SandboxResponseError("Sandbox service returned non-JSON output") from exc

        if response.status_code in {401, 403}:
            raise SandboxAuthError(json_response.get("detail", "auth failed"))

        if response.status_code == 404:
            raise SandboxNotFoundError(json_response.get("detail", "not found"))

        if response.status_code == 409:
            raise SandboxConflictError(
                json_response.get("detail", "conflict"),
                error_code=json_response.get("error_code"),
            )

        if response.status_code == 502:
            raise SandboxProvisioningError(json_response.get("detail", "provisioning failed"))

        if response.status_code == 503:
            if json_response.get("error_code") == "CAPACITY":
                raise SandboxCapacityError(
                    json_response.get("detail", "provider at host limit"),
                    retry_after=int(response.headers["Retry-After"]),
                )
            if json_response.get("error_code") == "PROVIDER_UNAVAILABLE":
                raise SandboxProviderUnavailableError(
                    json_response.get("detail", "provider unavailable"),
                    retry_after=int(response.headers["Retry-After"]),
                )
            raise SandboxUnavailableError(json_response.get("detail", "service unavailable"))

        if response.status_code == 422:
            # The detail is FastAPI's list of error dicts or the service's own sentence.
            detail = json_response.get("detail")
            if isinstance(detail, list):
                detail = "; ".join(error.get("msg", "") for error in detail)
            raise SandboxValidationError(detail or "validation error")

        if response.status_code >= 400:
            raise SandboxResponseError(json_response.get("detail", "error"))
        return json_response

    async def _get_client(self) -> httpx.AsyncClient:
        running_loop = asyncio.get_running_loop()
        if self._client and self._client_loop is running_loop:
            return self._client
        if not self._client_lock:
            self._client_lock = asyncio.Lock()
        async with self._client_lock:
            # Re-check under the lock; another coroutine may have raced
            # ahead.
            if self._client and self._client_loop is running_loop:
                return self._client
            if self._client:
                # Stale-loop client: closing on its own loop is unsafe,
                # so drop the reference and rely on GC. httpx will emit
                # an "unclosed client" warning, which is the correct
                # signal that the process-level lifecycle hook
                # (e.g. ASGI lifespan) didn't run on the previous loop.
                self._client = None
                self._client_loop = None
            self._client = httpx.AsyncClient(limits=_SANDBOX_HTTP_LIMITS)
            self._client_loop = running_loop
            return self._client
