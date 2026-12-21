#!/usr/bin/env python3
"""Authenticated Streamable HTTP endpoint for the Swarmholler MCP server.

This is an optional transport layered on top of the same ``MCPServer`` built by
:func:`mcp_server.build_server`.  It exists for agents that cannot launch a
local stdio process.  The daemon itself still does the work: this module only
adds HTTP, authentication, Host/Origin allowlists, and rate limiting.

Requirements
------------
``mcp==2.4.0`` (with starlette and uvicorn) is needed.  Install the optional
extra with ``python -m pip install '.[mcp]'`` or, in the checkout, use the
``.venv`` described by ``requirements-mcp.txt``::

    export SWARMHOLLER_HTTP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
    .venv/bin/python mcp_http.py                # http://127.0.0.1:8765/mcp
    .venv/bin/python mcp_http.py --port 9000    # any port; 0 picks an ephemeral one
    swarmholler-http --port 9000                # console entry point after install

Routes
------
``POST/GET/DELETE /mcp`` (configurable with ``--path``)
    Streamable HTTP MCP endpoint.  Every request needs
    ``Authorization: Bearer <token>``.  It is the standard MCP endpoint, so an
    MCP client only has to add the header.
``GET/HEAD /healthz``
    Read-only status JSON (``{"status": "ok", ...}``).  No bearer token is
    required, so a local supervisor can probe it.  It does not call the
    library, inspect credentials, or expose the token.

Authentication
--------------
The bearer token comes from ``SWARMHOLLER_HTTP_TOKEN`` or ``--token`` (the
flag wins if both are given; prefer the environment variable because command
lines are visible in process listings).  Startup is refused when the token is
missing, empty, contains whitespace, or is shorter than 16 characters.  The
comparison uses :func:`hmac.compare_digest`; rejected values are never logged
or echoed.  No token is accepted in a URL query string.

Network exposure
----------------
The default bind is ``127.0.0.1:8765``.  A non-loopback ``--host`` is refused
unless ``--allow-remote`` is also passed.  ``--allow-remote`` only permits the
bind; the Host/Origin allowlist is independent and defaults to loopback names
(``127.0.0.1``, ``localhost``, ``[::1]``, any port).  When exposing the port on
a network, also pass ``--allowed-host mcp.example.com`` (or
``mcp.example.com:*`` when clients include the port) and
``--allowed-origin https://mcp.example.com`` for browser-originated requests,
and terminate TLS at a trusted reverse proxy in front of this process.
Requests with a Host outside the allowlist get ``421``; requests with an Origin
outside it get ``403``.  No CORS headers are emitted, so allowing an Origin
does not open the endpoint to arbitrary cross-origin JavaScript; browsers will
still block responses unless a deliberate CORS proxy is used.

Rate limiting
-------------
A small in-memory fixed-window limiter allows ``--rate-limit`` requests per
``--rate-window`` seconds per client IP (default: 60 per 60 seconds).  Both
good and bad bearer attempts count, because the limiter runs before the token
check.  Exceeding it returns ``429`` with ``Retry-After`` and a small JSON
body.  ``/healthz`` is exempt.  Limits are per process and reset on restart.
The client key is the TCP peer address; ``--trust-proxy`` trusts
``X-Forwarded-For`` from a loopback reverse proxy (off by default so headers
cannot spoof the limit).

Logging never includes Authorization headers or tokens.  Uvicorn access logs
contain the path and status, not request headers.

Environment
-----------
``SWARMHOLLER_HTTP_TOKEN``
    Required bearer token unless ``--token`` is passed.
``SWARMHOLLER_DOWNLOAD_DIR``, ``SWARMHOLLER_STATE_DIR``,
``SWARMHOLLER_MAX_DOWNLOADS``
    Read by ``mcp_server.create_service()``, exactly as for the stdio server.

The tool surface, instructions, annotations, and job state are shared with the
stdio MCP server; see ``mcp_server.py`` and ``MCP.md``.
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

TOKEN_ENV = "SWARMHOLLER_HTTP_TOKEN"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_PATH = "/mcp"
HEALTH_PATH = "/healthz"

MIN_TOKEN_LENGTH = 16

#: Default requests allowed per client IP per window.
DEFAULT_RATE_LIMIT = 60
#: Default fixed-window length in seconds.
DEFAULT_RATE_WINDOW = 60.0

DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = (
    "127.0.0.1",
    "127.0.0.1:*",
    "localhost",
    "localhost:*",
    "[::1]",
    "[::1]:*",
)
DEFAULT_ALLOWED_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1",
    "http://127.0.0.1:*",
    "https://127.0.0.1",
    "https://127.0.0.1:*",
    "http://localhost",
    "http://localhost:*",
    "https://localhost",
    "https://localhost:*",
    "http://[::1]",
    "http://[::1]:*",
    "https://[::1]",
    "https://[::1]:*",
)

_INSTALL_HINT = (
    "The HTTP transport needs the optional MCP dependencies. Install them with "
    "`python3 -m pip install -r requirements-mcp.txt` or "
    "`python3 -m pip install 'swarmholler[mcp]'`."
)


class ConfigError(ValueError):
    """A user-facing configuration problem; the message never contains a secret."""


# ---------------------------------------------------------------------------
# Configuration helpers (stdlib only, so they work without the optional deps)
# ---------------------------------------------------------------------------


def validate_token(token: str | None) -> str:
    """Return a stripped bearer token, or raise :class:`ConfigError`.

    Tokens must be at least :data:`MIN_TOKEN_LENGTH` characters and must not
    contain whitespace.  The rejected value is never included in the error.
    """
    text = "" if token is None else str(token).strip()
    if not text:
        raise ConfigError(
            f"an HTTP bearer token is required: set {TOKEN_ENV} or pass --token"
        )
    if any(character.isspace() for character in text):
        raise ConfigError("the HTTP bearer token must not contain whitespace")
    if len(text) < MIN_TOKEN_LENGTH:
        raise ConfigError(
            f"the HTTP bearer token must be at least {MIN_TOKEN_LENGTH} characters; "
            "generate one with: python -c 'import secrets; print(secrets.token_urlsafe(32))'"
        )
    return text


def resolve_token(
    cli_token: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the token from ``--token`` (wins) or the environment.

    Raises :class:`ConfigError` for missing, empty, short, or malformed values.
    """
    source = os.environ if environ is None else environ
    raw = cli_token if cli_token is not None else source.get(TOKEN_ENV, "")
    return validate_token(raw)


def is_loopback_host(host: str) -> bool:
    """Whether *host* is a loopback address or ``localhost`` (not a wildcard)."""
    text = str(host or "").strip().strip("[]").lower()
    if not text:
        return False
    if text == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def validate_bind_host(host: str, *, allow_remote: bool = False) -> str:
    """Validate a bind address, refusing non-loopback hosts by default."""
    text = (host or "").strip()
    if not text:
        raise ConfigError("--host must not be empty")
    if any(character.isspace() for character in text):
        raise ConfigError("--host must be a single hostname or IP address")
    if not allow_remote and not is_loopback_host(text):
        raise ConfigError(
            f"refusing to bind non-loopback host {text!r}; pass --allow-remote to "
            "acknowledge network exposure and add --allowed-host/--allowed-origin "
            "for the names clients use"
        )
    # URL-style bracketed IPv6 is accepted for convenience, but socket/uvicorn
    # bind APIs expect the bare address ("::1", not "[::1]").
    if text.startswith("[") and text.endswith("]"):
        return text[1:-1]
    return text


def normalize_mcp_path(value: str) -> str:
    """Normalize the MCP route path; it must start with ``/`` and not be healthz."""
    text = str(value or "").strip()
    if not text or any(character.isspace() for character in text):
        raise ConfigError("--path must be a non-empty URL path such as /mcp")
    if "?" in text or "#" in text:
        raise ConfigError(
            "--path must be a plain path without a query string or fragment"
        )
    if not text.startswith("/"):
        raise ConfigError("--path must start with '/'")
    normalized = "/" + text.strip("/")
    if normalized == HEALTH_PATH:
        raise ConfigError(f"--path cannot be {HEALTH_PATH}; that path is reserved")
    return normalized


def match_allowlist(value: str, entries: Iterable[str]) -> bool:
    """Match a Host/Origin value against exact entries or ``base:*`` any-port entries.

    The matching rules mirror ``mcp.server.transport_security._is_allowed`` so
    our pre-auth guard and the SDK's own transport validation agree.
    """
    text = (value or "").strip().lower()
    if not text:
        return False
    allowed = {str(entry).strip().lower() for entry in entries if str(entry).strip()}
    if text in allowed:
        return True
    base, colon, port = text.rpartition(":")
    return bool(colon and port.isascii() and port.isdigit() and f"{base}:*" in allowed)


def origin_is_allowed(origin: str, entries: Iterable[str]) -> bool:
    """Whether a request Origin header is permitted by the allowlist.

    Besides exact/any-port entries, a non-HTTP scheme wildcard such as
    ``vscode://*`` is supported (the SDK does the same).  ``http://*`` and
    ``https://*`` are deliberately never treated as wildcards.
    """
    if match_allowlist(origin, entries):
        return True
    scheme, separator, _ = (origin or "").strip().lower().partition("://")
    if not separator or scheme in ("http", "https"):
        return False
    return any(str(entry).strip().lower() == f"{scheme}://*" for entry in entries)


def bearer_is_valid(authorization_headers: Sequence[str], token: str) -> bool:
    """Constant-time check of an ``Authorization: Bearer <token>`` header list."""
    if len(authorization_headers) != 1:
        return False
    value = authorization_headers[0].strip()
    scheme, separator, credentials = value.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return False
    provided = credentials.strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), token.encode("utf-8"))


def _clean_allowlist(values: Iterable[str], *, kind: str) -> tuple[str, ...]:
    """Validate allowlist entries and return a de-duplicated tuple."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        entry = str(raw).strip()
        if not entry or any(character.isspace() for character in entry):
            raise ConfigError(
                f"{kind} allowlist entries must be non-empty and contain no whitespace"
            )
        lowered = entry.lower()
        if kind == "host":
            if "://" in entry or "/" in entry:
                raise ConfigError(
                    f"invalid host allowlist entry {entry!r}: pass only a hostname/IP, "
                    "optionally followed by ':port' or ':*'"
                )
            host_part = entry.removesuffix(":*")
            if "*" in host_part:
                raise ConfigError(
                    f"invalid host allowlist entry {entry!r}: wildcards are only "
                    "supported as a trailing ':*' any-port suffix"
                )
        else:
            scheme, separator, rest = entry.partition("://")
            if not separator or not scheme:
                raise ConfigError(
                    f"invalid origin allowlist entry {entry!r}: include a scheme, "
                    "for example https://mcp.example.com"
                )
            if "/" in rest:
                raise ConfigError(
                    f"invalid origin allowlist entry {entry!r}: do not include a path"
                )
            if scheme.lower() in ("http", "https") and rest == "*":
                raise ConfigError(
                    "an http(s) origin wildcard would allow any website; list each "
                    "allowed origin or an origin with a trailing ':*' port wildcard"
                )
            if "*" in rest and rest != "*" and not rest.endswith(":*"):
                raise ConfigError(
                    f"invalid origin allowlist entry {entry!r}: wildcards are only "
                    "supported as a trailing ':*' port suffix"
                )
        if lowered not in seen:
            seen.add(lowered)
            cleaned.append(entry)
    return tuple(cleaned)


def _validate_rate_settings(limit: int, window_seconds: float) -> tuple[int, float]:
    try:
        numeric_limit = int(limit)
    except (TypeError, ValueError):
        raise ConfigError(
            "--rate-limit must be a non-negative integer (0 disables)"
        ) from None
    if isinstance(limit, bool) or numeric_limit != limit or numeric_limit < 0:
        raise ConfigError("--rate-limit must be a non-negative integer (0 disables)")
    try:
        numeric_window = float(window_seconds)
    except (TypeError, ValueError):
        raise ConfigError(
            "--rate-window must be a positive number of seconds"
        ) from None
    if numeric_limit > 0 and (not math.isfinite(numeric_window) or numeric_window <= 0):
        raise ConfigError("--rate-window must be a positive number of seconds")
    return numeric_limit, numeric_window


# ---------------------------------------------------------------------------
# In-memory fixed-window rate limiter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of one limiter check."""

    allowed: bool
    limit: int
    remaining: int
    retry_after: float = 0.0


class FixedWindowRateLimiter:
    """Thread-safe in-memory fixed-window limiter keyed by client IP.

    Each client gets ``limit`` requests per ``window_seconds``.  The state is
    reset when the window elapses and is pruned once more than ``max_clients``
    keys are tracked, so a burst of source addresses cannot grow memory
    without bound.  Restarting the process resets all counters.
    """

    def __init__(
        self,
        limit: int = DEFAULT_RATE_LIMIT,
        window_seconds: float = DEFAULT_RATE_WINDOW,
        *,
        max_clients: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(limit, bool) or int(limit) < 1:
            raise ValueError("limit must be a positive integer")
        if not math.isfinite(float(window_seconds)) or float(window_seconds) <= 0:
            raise ValueError("window_seconds must be a positive number")
        if int(max_clients) < 1:
            raise ValueError("max_clients must be a positive integer")
        self._limit = int(limit)
        self._window = float(window_seconds)
        self._max_clients = int(max_clients)
        self._clock = clock
        self._lock = threading.Lock()
        # client key -> (window start, requests seen in this window)
        self._clients: dict[str, tuple[float, int]] = {}

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def window_seconds(self) -> float:
        return self._window

    def check(self, client: str) -> RateLimitDecision:
        """Consume one slot for *client* if available."""
        key = client or "unknown"
        now = self._clock()
        with self._lock:
            start, count = self._clients.get(key, (now, 0))
            if now - start >= self._window or now < start:
                start, count = now, 0
            if count >= self._limit:
                self._clients[key] = (start, count)
                retry_after = max(0.0, self._window - (now - start))
                return RateLimitDecision(False, self._limit, 0, retry_after)
            count += 1
            self._clients[key] = (start, count)
            if len(self._clients) > self._max_clients:
                self._prune(now)
            return RateLimitDecision(True, self._limit, self._limit - count)

    def _prune(self, now: float) -> None:
        expired = [
            key
            for key, (start, _count) in self._clients.items()
            if now - start >= self._window or now < start
        ]
        for key in expired:
            self._clients.pop(key, None)
        while len(self._clients) > self._max_clients:
            oldest = min(self._clients, key=lambda key: self._clients[key][0])
            del self._clients[oldest]

    def tracked_clients(self) -> int:
        """Number of client keys currently tracked (useful for diagnostics/tests)."""
        with self._lock:
            return len(self._clients)


# ---------------------------------------------------------------------------
# ASGI guard: rate limit, Host/Origin allowlist, bearer auth
# ---------------------------------------------------------------------------


async def _send_json(
    send: Any,
    status: int,
    payload: Mapping[str, Any],
    headers: Mapping[str, str] | None = None,
) -> None:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    raw_headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    for name, value in (headers or {}).items():
        raw_headers.append(
            (name.lower().encode("latin-1"), str(value).encode("latin-1"))
        )
    await send(
        {"type": "http.response.start", "status": int(status), "headers": raw_headers}
    )
    await send({"type": "http.response.body", "body": body})


class HTTPGuardMiddleware:
    """Pure-ASGI gate in front of the Streamable HTTP app.

    Order: Host/Origin allowlist, health exemption, per-IP rate limit, bearer
    auth, then the MCP app.  The SDK's own transport security is also enabled
    with the same allowlists, so the MCP route stays protected even if this
    middleware is bypassed by a future refactor.
    """

    def __init__(
        self,
        app: Any,
        *,
        token: str,
        allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS,
        allowed_origins: Iterable[str] = DEFAULT_ALLOWED_ORIGINS,
        rate_limiter: FixedWindowRateLimiter | None = None,
    ) -> None:
        self.app = app
        self._token = validate_token(token)
        self._allowed_hosts = tuple(allowed_hosts)
        self._allowed_origins = tuple(allowed_origins)
        self._rate_limiter = rate_limiter

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        header_pairs = scope.get("headers") or []
        host_values = [
            value.decode("latin-1")
            for name, value in header_pairs
            if name.lower() == b"host"
        ]
        if len(host_values) != 1 or not match_allowlist(
            host_values[0], self._allowed_hosts
        ):
            await _send_json(
                send,
                421,
                {
                    "error": "invalid_host",
                    "message": "Host header is not in the allowed host list",
                },
            )
            return

        origin_values = [
            value.decode("latin-1")
            for name, value in header_pairs
            if name.lower() == b"origin"
        ]
        if len(origin_values) > 1 or (
            origin_values
            and not origin_is_allowed(origin_values[0], self._allowed_origins)
        ):
            await _send_json(
                send,
                403,
                {
                    "error": "invalid_origin",
                    "message": "Origin header is not in the allowed origin list",
                },
            )
            return

        if (scope.get("path") or "") == HEALTH_PATH:
            await self.app(scope, receive, send)
            return

        client = scope.get("client") or ()
        client_key = str(client[0]) if client and client[0] else "unknown"
        if self._rate_limiter is not None:
            decision = self._rate_limiter.check(client_key)
            if not decision.allowed:
                retry_after = max(1, math.ceil(decision.retry_after))
                await _send_json(
                    send,
                    429,
                    {
                        "error": "rate_limited",
                        "message": "Too many requests; retry later",
                        "retry_after": retry_after,
                    },
                    headers={"Retry-After": str(retry_after)},
                )
                return

        authorization_values = [
            value.decode("latin-1")
            for name, value in header_pairs
            if name.lower() == b"authorization"
        ]
        if not bearer_is_valid(authorization_values, self._token):
            await _send_json(
                send,
                401,
                {
                    "error": "unauthorized",
                    "message": "A valid bearer token is required",
                },
                headers={"WWW-Authenticate": 'Bearer realm="swarmholler"'},
            )
            return

        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Application builder and CLI
# ---------------------------------------------------------------------------


def _require_http_dependencies() -> None:
    try:
        import starlette  # noqa: F401
        import uvicorn  # noqa: F401

        import mcp_server  # noqa: F401
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ImportError(_INSTALL_HINT) from exc


def build_app(
    service: Any | None = None,
    *,
    token: str,
    path: str = DEFAULT_PATH,
    allowed_hosts: Iterable[str] | None = None,
    allowed_origins: Iterable[str] | None = None,
    rate_limit: int = DEFAULT_RATE_LIMIT,
    rate_window: float = DEFAULT_RATE_WINDOW,
    json_response: bool = False,
) -> Any:
    """Build the guarded Starlette app around ``mcp_server.build_server()``.

    Parameters
    ----------
    service:
        Optional ``agent_service.AgentService`` (or compatible fake) injected
        into ``mcp_server.build_server``.  ``None`` uses
        ``mcp_server.create_service()``, which reads the ``SWARMHOLLER_*``
        environment variables.
    token:
        Bearer token; validated here so building an app directly cannot skip
        the strength checks.
    path:
        Streamable HTTP endpoint path (default ``/mcp``).
    allowed_hosts, allowed_origins:
        Complete allowlists.  ``None`` uses the loopback defaults from
        :data:`DEFAULT_ALLOWED_HOSTS` / :data:`DEFAULT_ALLOWED_ORIGINS`.
        Entries may end in ``:*`` to match any port.
    rate_limit, rate_window:
        Per-client-IP fixed window; ``rate_limit=0`` disables limiting.
    json_response:
        Ask the MCP SDK to answer POSTs with plain ``application/json``
        instead of SSE events.  SSE is the SDK/spec default.

    The returned app includes the ``/healthz`` route and the MCP session
    manager lifespan, so it can be served directly with uvicorn::

        uvicorn.run(build_app(token=...), host="127.0.0.1", port=0)

    Raises :class:`ConfigError` for invalid settings and :class:`ImportError`
    (with an install hint) when the optional MCP dependencies are absent.
    """
    validated_token = validate_token(token)
    mcp_path = normalize_mcp_path(path)
    hosts = _clean_allowlist(
        DEFAULT_ALLOWED_HOSTS if allowed_hosts is None else allowed_hosts,
        kind="host",
    )
    origins = _clean_allowlist(
        DEFAULT_ALLOWED_ORIGINS if allowed_origins is None else allowed_origins,
        kind="origin",
    )
    if not hosts:
        raise ConfigError("at least one allowed host entry is required")
    if not origins:
        raise ConfigError("at least one allowed origin entry is required")
    numeric_limit, numeric_window = _validate_rate_settings(rate_limit, rate_window)
    limiter = (
        FixedWindowRateLimiter(numeric_limit, numeric_window) if numeric_limit else None
    )

    _require_http_dependencies()

    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.responses import JSONResponse

    import mcp_server

    server = mcp_server.build_server(service)
    health_body = {
        "status": "ok",
        "service": mcp_server.SERVER_NAME,
        "version": mcp_server.SERVER_VERSION,
        "transport": "streamable-http",
        "mcp_endpoint": mcp_path,
    }

    async def healthz(_request: Any) -> Any:
        # Read-only: no service calls, credentials, or filesystem inspection.
        return JSONResponse(health_body, headers={"Cache-Control": "no-store"})

    server.custom_route(HEALTH_PATH, ["GET"], include_in_schema=False)(healthz)

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(hosts),
        allowed_origins=list(origins),
    )
    app = server.streamable_http_app(
        streamable_http_path=mcp_path,
        json_response=json_response,
        transport_security=security,
    )
    app.add_middleware(
        HTTPGuardMiddleware,
        token=validated_token,
        allowed_hosts=hosts,
        allowed_origins=origins,
        rate_limiter=limiter,
    )
    # Non-secret introspection for tests/operators; deliberately no token.
    app.state.swarmholler_http = {
        "path": mcp_path,
        "health_path": HEALTH_PATH,
        "allowed_hosts": hosts,
        "allowed_origins": origins,
        "rate_limit": numeric_limit,
        "rate_window": numeric_window,
        "rate_limiter": limiter,
        "json_response": bool(json_response),
    }
    return app


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser (kept separate so tests can inspect it)."""
    parser = argparse.ArgumentParser(
        prog="swarmholler-http",
        description=(
            "Run the Swarmholler MCP server over authenticated Streamable HTTP. "
            "Requires the mcp extra (requirements-mcp.txt)."
        ),
        epilog=(
            "Environment: SWARMHOLLER_HTTP_TOKEN is the preferred way to supply "
            "the bearer token. SWARMHOLLER_DOWNLOAD_DIR, SWARMHOLLER_STATE_DIR and "
            "SWARMHOLLER_MAX_DOWNLOADS configure the shared service."
        ),
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=(
            f"bind address (default {DEFAULT_HOST}); non-loopback addresses are "
            "refused unless --allow-remote is given"
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"TCP port (default {DEFAULT_PORT}); 0 picks an ephemeral port",
    )
    parser.add_argument(
        "--path",
        default=DEFAULT_PATH,
        help=f"MCP endpoint path (default {DEFAULT_PATH}); /healthz is reserved",
    )
    parser.add_argument(
        "--token",
        default=None,
        help=(
            f"bearer token (prefer {TOKEN_ENV}); must be at least "
            f"{MIN_TOKEN_LENGTH} characters without whitespace"
        ),
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help=(
            "permit binding a non-loopback --host; this does not widen the Host/"
            "Origin allowlist or add TLS"
        ),
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        metavar="HOST[:PORT]",
        help=(
            "extra Host header entry to accept, repeatable; use 'name:*' for any "
            "port (loopback names are always included)"
        ),
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=None,
        metavar="ORIGIN",
        help=(
            "extra Origin header entry to accept, repeatable, e.g. "
            "https://mcp.example.com (loopback origins are always included)"
        ),
    )
    parser.add_argument(
        "--rate-limit",
        type=int,
        default=DEFAULT_RATE_LIMIT,
        metavar="N",
        help=(
            f"requests allowed per client IP per window (default {DEFAULT_RATE_LIMIT}; "
            "0 disables)"
        ),
    )
    parser.add_argument(
        "--rate-window",
        type=float,
        default=DEFAULT_RATE_WINDOW,
        metavar="SECONDS",
        help=f"rate-limit window length in seconds (default {DEFAULT_RATE_WINDOW:g})",
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        help=(
            "return application/json from POSTs instead of the default SSE "
            "event stream (useful for simple HTTP clients)"
        ),
    )
    parser.add_argument(
        "--trust-proxy",
        action="store_true",
        help=(
            "trust X-Forwarded-For from a loopback reverse proxy for rate-limit "
            "keys (off by default; never enable when clients connect directly)"
        ),
    )
    parser.add_argument(
        "--log-level",
        choices=("debug", "info", "warning", "error"),
        default="info",
        help="uvicorn log level (default info); request headers are never logged",
    )
    return parser


def _server_url(host: str, port: int, path: str) -> str:
    shown_host = host
    if ":" in host and not host.startswith("["):
        shown_host = f"[{host}]"
    return f"http://{shown_host}:{port}{path}"


def main(argv: Sequence[str] | None = None) -> int:
    """Console entry point: validate configuration, then serve until interrupted."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        token = resolve_token(args.token)
        host = validate_bind_host(args.host, allow_remote=args.allow_remote)
        if not 0 <= args.port <= 65535:
            raise ConfigError("--port must be between 0 and 65535")
        path = normalize_mcp_path(args.path)
        allowed_hosts = _clean_allowlist(
            DEFAULT_ALLOWED_HOSTS + tuple(args.allowed_host or ()), kind="host"
        )
        allowed_origins = _clean_allowlist(
            DEFAULT_ALLOWED_ORIGINS + tuple(args.allowed_origin or ()), kind="origin"
        )
        _validate_rate_settings(args.rate_limit, args.rate_window)
    except ConfigError as exc:
        parser.error(str(exc))

    if args.token is not None:
        print(
            f"note: --token is visible in process listings; prefer {TOKEN_ENV}.",
            file=sys.stderr,
            flush=True,
        )
    if not is_loopback_host(host):
        print(
            f"warning: binding non-loopback address {host}; terminate TLS at a "
            "trusted reverse proxy before exposing this plain-HTTP listener",
            file=sys.stderr,
            flush=True,
        )
        if not args.allowed_host:
            print(
                "warning: the Host allowlist still contains only loopback names; "
                "add --allowed-host for each name remote clients use, or they "
                "will receive 421",
                file=sys.stderr,
                flush=True,
            )
        if not args.allowed_origin:
            print(
                "warning: the Origin allowlist still contains only loopback "
                "origins; add --allowed-origin for browser-originated clients",
                file=sys.stderr,
                flush=True,
            )

    try:
        app = build_app(
            None,
            token=token,
            path=path,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
            rate_limit=args.rate_limit,
            rate_window=args.rate_window,
            json_response=args.json_response,
        )
    except ImportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ConfigError as exc:  # defensive: helpers above should catch this first
        parser.error(str(exc))

    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - depends on the environment
        print(f"error: {_INSTALL_HINT} ({exc})", file=sys.stderr)
        return 2

    url = _server_url(host, args.port, path)
    health = _server_url(host, args.port, HEALTH_PATH)
    rate_text = (
        f"{args.rate_limit} per {args.rate_window:g}s per client IP"
        if args.rate_limit
        else "disabled"
    )
    if args.port == 0:
        print(
            "Swarmholler MCP HTTP starting on an ephemeral port "
            f"(requested {url}); auth: bearer; rate limit: {rate_text}; "
            f"health: {health}",
            file=sys.stderr,
            flush=True,
        )
    else:
        print(
            f"Swarmholler MCP HTTP listening on {url} "
            f"(auth: bearer; rate limit: {rate_text}; health: {health})",
            file=sys.stderr,
            flush=True,
        )
    config = uvicorn.Config(
        app,
        host=host,
        port=args.port,
        log_level=args.log_level,
        access_log=True,
        proxy_headers=bool(args.trust_proxy),
        forwarded_allow_ips="127.0.0.1,::1" if args.trust_proxy else None,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    try:
        server.run()
    except KeyboardInterrupt:  # pragma: no cover - interactive shutdown
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
