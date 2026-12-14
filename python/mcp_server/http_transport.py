"""Secure Streamable HTTP configuration for the EPLAN MCP server.

Stdio remains the default and the recommended local transport.  HTTP exists
for the SSH-tunnel workflow (bind loopback on the EPLAN machine, forward the
port) and, only with an explicit bearer token and Host allow-list, for a
trusted LAN bind.

Security rules enforced here:

* loopback binds may run without a token, but Host/Origin validation is
  always explicit;
* non-loopback binds refuse to start without ``EPLAN_MCP_HTTP_TOKEN``;
* wildcard binds additionally require ``EPLAN_MCP_HTTP_ALLOWED_HOSTS``,
  because the server cannot know which Host names clients will use;
* request bodies, sessions and per-client request rate are bounded.
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings

__all__ = [
    "HttpConfig",
    "StaticTokenVerifier",
    "auth_config_from_env",
    "build_http_app",
    "http_config_from_env",
    "is_loopback_host",
    "run_http",
]

TOKEN_ENV = "EPLAN_MCP_HTTP_TOKEN"
ALLOWED_HOSTS_ENV = "EPLAN_MCP_HTTP_ALLOWED_HOSTS"
ALLOWED_ORIGINS_ENV = "EPLAN_MCP_HTTP_ALLOWED_ORIGINS"
RATE_LIMIT_ENV = "EPLAN_MCP_HTTP_RATE_LIMIT_PER_MINUTE"
MAX_BODY_ENV = "EPLAN_MCP_HTTP_MAX_BODY_BYTES"

_LOOPBACK_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
_LOOPBACK_ORIGINS = (
    "http://127.0.0.1:*",
    "http://localhost:*",
    "http://[::1]:*",
    "https://127.0.0.1:*",
    "https://localhost:*",
    "https://[::1]:*",
)


def is_loopback_host(host: str) -> bool:
    host = (host or "").strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_wildcard_host(host: str) -> bool:
    return (host or "").strip() in ("0.0.0.0", "::", "[::]", "*")


def _csv_env(env, name):
    raw = env.get(name, "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def _int_env(env, name, default, minimum, maximum):
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer in {minimum}..{maximum}, got {raw!r}") from None
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in {minimum}..{maximum}, got {raw!r}")
    return value


@dataclass(frozen=True)
class HttpConfig:
    host: str = "127.0.0.1"
    port: int = 8321
    token: str | None = None
    allowed_hosts: tuple[str, ...] = _LOOPBACK_HOSTS
    allowed_origins: tuple[str, ...] = _LOOPBACK_ORIGINS
    rate_limit_per_minute: int = 120
    max_body_bytes: int = 4 * 1024 * 1024
    max_sessions: int = 32
    session_idle_timeout: float = 1800.0

    @property
    def resource_url(self) -> str:
        host = self.host.strip()
        # A wildcard bind is reached through an allowed Host name; the token
        # resource still needs one stable URL.  Use the first allowed host
        # pattern's concrete host when available.
        if _is_wildcard_host(host):
            for allowed in self.allowed_hosts:
                candidate = allowed.removesuffix(":*").strip("[]")
                if candidate and "*" not in candidate:
                    host = candidate
                    break
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}/mcp"

    @property
    def issuer_url(self) -> str:
        return self.resource_url.removesuffix("/mcp")

    def transport_security(self) -> TransportSecuritySettings:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(self.allowed_hosts),
            allowed_origins=list(self.allowed_origins),
        )

    def auth_settings(self) -> AuthSettings | None:
        if not self.token:
            return None
        return AuthSettings(
            issuer_url=self.issuer_url,
            resource_server_url=self.resource_url,
            service_documentation_url="https://covaga.dev",
            required_scopes=["eplan"],
            validate_token_resource=True,
        )

    def token_verifier(self):
        if not self.token:
            return None
        return StaticTokenVerifier(self.token, self.resource_url)


def http_config_from_env(env=None) -> HttpConfig:
    """Parse and validate HTTP settings; raises ValueError with a clear fix."""
    env = os.environ if env is None else env
    host = (env.get("MCP_HOST") or "127.0.0.1").strip()
    port = _int_env(env, "MCP_PORT", 8321, 1, 65535)
    token = (env.get(TOKEN_ENV) or "").strip() or None
    allowed_hosts = _csv_env(env, ALLOWED_HOSTS_ENV)
    allowed_origins = _csv_env(env, ALLOWED_ORIGINS_ENV)

    if not is_loopback_host(host) and not token:
        raise ValueError(
            f"Refusing to bind MCP HTTP to non-loopback host {host!r} without "
            f"authentication. Set {TOKEN_ENV} to a long random bearer token, "
            "or bind 127.0.0.1 and use an SSH tunnel."
        )
    if token and len(token) < 24:
        raise ValueError(f"{TOKEN_ENV} must be at least 24 characters long.")
    if _is_wildcard_host(host) and not allowed_hosts:
        raise ValueError(
            f"Refusing wildcard MCP HTTP bind {host!r} without "
            f"{ALLOWED_HOSTS_ENV} (comma-separated Host values, e.g. "
            "'eplan-pc.local:*,192.168.1.20:*')."
        )

    if not allowed_hosts:
        if is_loopback_host(host):
            allowed_hosts = list(_LOOPBACK_HOSTS)
        else:
            display_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
            allowed_hosts = [f"{display_host}:*"]
    if not allowed_origins and is_loopback_host(host):
        allowed_origins = list(_LOOPBACK_ORIGINS)
    # For a non-loopback bind with no explicit origins, browser Origin
    # headers are rejected; non-browser MCP clients normally send none.

    return HttpConfig(
        host=host,
        port=port,
        token=token,
        allowed_hosts=tuple(allowed_hosts),
        allowed_origins=tuple(allowed_origins),
        rate_limit_per_minute=_int_env(env, RATE_LIMIT_ENV, 120, 1, 100_000),
        max_body_bytes=_int_env(env, MAX_BODY_ENV, 4 * 1024 * 1024, 1024, 64 * 1024 * 1024),
    )


def auth_config_from_env(env=None) -> HttpConfig | None:
    """Config needed at MCPServer construction time, if a token is set.

    Bind-safety validation belongs to ``http_config_from_env`` and runs when
    HTTP is actually selected; importing the server for stdio must not fail
    because HTTP-only variables are incomplete.  The token itself is still
    length-checked here so a weak token is never silently accepted.
    """
    env = os.environ if env is None else env
    token = (env.get(TOKEN_ENV) or "").strip() or None
    if not token:
        return None
    if len(token) < 24:
        raise ValueError(f"{TOKEN_ENV} must be at least 24 characters long.")
    host = (env.get("MCP_HOST") or "127.0.0.1").strip()
    port = _int_env(env, "MCP_PORT", 8321, 1, 65535)
    allowed_hosts = _csv_env(env, ALLOWED_HOSTS_ENV)
    if not allowed_hosts:
        allowed_hosts = list(_LOOPBACK_HOSTS) if is_loopback_host(host) else [f"{host}:*"]
    return HttpConfig(
        host=host,
        port=port,
        token=token,
        allowed_hosts=tuple(allowed_hosts),
        allowed_origins=tuple(_csv_env(env, ALLOWED_ORIGINS_ENV)),
    )


class StaticTokenVerifier:
    """Constant-time verifier for the operator-supplied bearer token."""

    def __init__(self, token: str, resource_url: str):
        self._token = token
        self._resource_url = resource_url

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token or "", self._token):
            return None
        return AccessToken(
            token=token,
            client_id="eplan-local-http",
            scopes=["eplan"],
            resource=self._resource_url,
            subject="local-operator",
        )


class RateLimitMiddleware:
    """Small per-client fixed-window limiter for the HTTP transport.

    EPLAN serialises tool execution anyway; this bound exists so a broken or
    hostile client cannot queue unbounded HTTP work against the desktop.
    """

    def __init__(self, app, limit_per_minute: int):
        self.app = app
        self.limit = max(1, int(limit_per_minute))
        self._hits = defaultdict(deque)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        client = scope.get("client") or ("unknown", 0)
        key = str(client[0])
        now = time.monotonic()
        hits = self._hits[key]
        while hits and hits[0] <= now - 60:
            hits.popleft()
        if len(hits) >= self.limit:
            body = b'{"error":"rate_limited","error_description":"Too many MCP HTTP requests"}'
            await send({
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"retry-after", b"60"),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        hits.append(now)
        await self.app(scope, receive, send)


def build_http_app(app, config: HttpConfig):
    """Wrap the SDK Streamable HTTP app with explicit limits."""
    starlette_app = app.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=False,
        stateless_http=False,
        max_request_body_size=config.max_body_bytes,
        session_idle_timeout=config.session_idle_timeout,
        max_sessions=config.max_sessions,
        transport_security=config.transport_security(),
        host=config.host,
    )
    return RateLimitMiddleware(starlette_app, config.rate_limit_per_minute)


def run_http(app, config: HttpConfig) -> None:
    """Serve ``app`` over Streamable HTTP using the validated config."""
    import uvicorn

    uvicorn.run(
        build_http_app(app, config),
        host=config.host,
        port=config.port,
        log_level="info",
        # Uvicorn access logs go to stdout by default.  Keep stdout clean in
        # every transport; operational logs remain on stderr.
        access_log=False,
    )
