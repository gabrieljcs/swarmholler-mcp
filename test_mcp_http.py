"""Tests for the optional authenticated Streamable HTTP MCP transport.

The configuration and rate-limiter tests need only the standard library, so the
system-Python suite exercises them.  The transport tests start a real uvicorn
server on an ephemeral loopback port and are skipped unless ``mcp``, starlette,
and uvicorn are installed::

    python3 -m unittest -q            # stdlib only; transport tests skip
    .venv/bin/python -m unittest -q   # requirements-mcp.txt; full transport

No test uses an external network.  Every HTTP request goes to 127.0.0.1, the
MCP service uses temporary download/state directories, and only read-only MCP
tools are called.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import importlib
import io
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import mcp_http

ROOT = Path(__file__).resolve().parent
TOKEN = "test-token-0123456789abcdef"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "swarmholler-http-tests", "version": "1.0"},
    },
}
PROTOCOL_VERSION = "2025-11-25"

try:  # Optional dependency group: requirements-mcp.txt
    import httpx2
    import starlette  # noqa: F401
    import uvicorn
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    HTTP_DEPS = True
except ImportError:  # Keep the standard-library-only test suite runnable.
    httpx2 = None
    uvicorn = None
    ClientSession = None
    streamable_http_client = None
    HTTP_DEPS = False

SKIP_HTTP = "Install requirements-mcp.txt to test the HTTP transport"

# The SDK logs every request and session transition at INFO; keep test output
# readable.  Warnings/errors (for example a rejected Host header) still show.
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("mcp").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: str | bytes | None = None,
    host: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Send one real HTTP/1.1 request to the loopback test server."""
    request_headers = dict(headers or {})
    if host is not None:
        request_headers["Host"] = host
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        payload = response.read()
        response_headers = {key.lower(): value for key, value in response.getheaders()}
        return response.status, response_headers, payload
    finally:
        connection.close()


def rpc_messages(headers: dict[str, str], body: bytes) -> list[dict]:
    """Decode JSON-RPC messages from a JSON or SSE response body."""
    content_type = headers.get("content-type", "")
    text = body.decode("utf-8")
    if "text/event-stream" not in content_type:
        return [json.loads(text)] if text.strip() else []
    messages: list[dict] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        data = [
            line[len("data:") :].strip()
            for line in block.split("\n")
            if line.startswith("data:")
        ]
        if data:
            messages.append(json.loads("\n".join(data)))
    return messages


@contextlib.contextmanager
def run_test_server(app):
    """Run *app* under uvicorn in a background thread on an ephemeral port."""
    assert uvicorn is not None, SKIP_HTTP
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run, name="swarmholler-http-test", daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not server.started:
        thread.join(timeout=5)
        raise RuntimeError("test HTTP server failed to start")
    try:
        # port=0: uvicorn bound a free loopback port; read the real number.
        port = server.servers[0].sockets[0].getsockname()[1]
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        if thread.is_alive():
            raise RuntimeError("test HTTP server did not stop")


# ---------------------------------------------------------------------------
# Configuration and allowlist helpers (stdlib only)
# ---------------------------------------------------------------------------


class ConfigHelperTest(unittest.TestCase):
    def test_validate_token_accepts_a_stripped_strong_token(self):
        self.assertEqual(mcp_http.validate_token(f"  {TOKEN}\n"), TOKEN)
        long_token = "a" * mcp_http.MIN_TOKEN_LENGTH
        self.assertEqual(mcp_http.validate_token(long_token), long_token)

    def test_validate_token_rejects_empty_short_and_whitespace(self):
        for value in (None, "", "   ", "short", "a" * 15, "has space 0123456789"):
            with self.subTest(value=value), self.assertRaises(mcp_http.ConfigError):
                mcp_http.validate_token(value)

    def test_validate_token_error_does_not_echo_the_candidate(self):
        secret = "tiny-secret"
        with self.assertRaises(mcp_http.ConfigError) as caught:
            mcp_http.validate_token(secret)
        self.assertNotIn(secret, str(caught.exception))
        self.assertIn(str(mcp_http.MIN_TOKEN_LENGTH), str(caught.exception))

    def test_resolve_token_cli_wins_and_env_is_fallback(self):
        env_token = "env-token-0123456789abcdef"
        cli_token = "cli-token-0123456789abcdef"
        self.assertEqual(
            mcp_http.resolve_token(cli_token, {mcp_http.TOKEN_ENV: env_token}),
            cli_token,
        )
        self.assertEqual(
            mcp_http.resolve_token(None, {mcp_http.TOKEN_ENV: env_token}), env_token
        )
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.resolve_token(None, {})
        # An explicit empty --token must not silently fall back to the env.
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.resolve_token("", {mcp_http.TOKEN_ENV: env_token})

    def test_loopback_host_detection(self):
        for host in (
            "127.0.0.1",
            "127.0.0.2",
            "localhost",
            "LOCALHOST",
            "::1",
            "[::1]",
        ):
            with self.subTest(host=host):
                self.assertTrue(mcp_http.is_loopback_host(host))
        for host in (
            "",
            "0.0.0.0",
            "::",
            "10.0.0.1",
            "192.168.1.2",
            "example.com",
            "localhost.example",
        ):
            with self.subTest(host=host):
                self.assertFalse(mcp_http.is_loopback_host(host))

    def test_validate_bind_host_refuses_remote_by_default(self):
        self.assertEqual(mcp_http.validate_bind_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(mcp_http.validate_bind_host("::1"), "::1")
        self.assertEqual(mcp_http.validate_bind_host("[::1]"), "::1")
        with self.assertRaises(mcp_http.ConfigError) as caught:
            mcp_http.validate_bind_host("0.0.0.0")
        self.assertIn("--allow-remote", str(caught.exception))
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.validate_bind_host("example.com")
        self.assertEqual(
            mcp_http.validate_bind_host("0.0.0.0", allow_remote=True), "0.0.0.0"
        )
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.validate_bind_host("  ")

    def test_normalize_mcp_path(self):
        self.assertEqual(mcp_http.normalize_mcp_path("/mcp"), "/mcp")
        self.assertEqual(mcp_http.normalize_mcp_path("/rpc/"), "/rpc")
        self.assertEqual(mcp_http.normalize_mcp_path("/"), "/")
        for bad in (
            "",
            "mcp",
            "/healthz",
            "/healthz/",
            "/mcp?x=1",
            "/mcp#frag",
            "/m cp",
        ):
            with self.subTest(path=bad), self.assertRaises(mcp_http.ConfigError):
                mcp_http.normalize_mcp_path(bad)

    def test_default_host_allowlist_is_loopback_only(self):
        hosts = mcp_http.DEFAULT_ALLOWED_HOSTS
        for allowed in (
            "127.0.0.1:8765",
            "127.0.0.1",
            "LOCALHOST:6274",
            "localhost",
            "[::1]:8765",
            "[::1]",
        ):
            with self.subTest(host=allowed):
                self.assertTrue(mcp_http.match_allowlist(allowed, hosts))
        for rejected in (
            "evil.example",
            "evil.example:8765",
            "localhost.evil.example:8765",
            "127.0.0.1.evil.example:8765",
            "127.0.0.1:8765.evil",
            "",
        ):
            with self.subTest(host=rejected):
                self.assertFalse(mcp_http.match_allowlist(rejected, hosts))

    def test_custom_host_allowlist_exact_and_any_port(self):
        entries = ("mcp.example.com", "internal.test:*")
        self.assertTrue(mcp_http.match_allowlist("mcp.example.com", entries))
        self.assertFalse(mcp_http.match_allowlist("mcp.example.com:443", entries))
        self.assertTrue(mcp_http.match_allowlist("internal.test:9443", entries))
        self.assertTrue(mcp_http.match_allowlist("INTERNAL.TEST:9443", entries))
        self.assertFalse(mcp_http.match_allowlist("internal.test", entries))
        self.assertFalse(mcp_http.match_allowlist("sub.internal.test:9443", entries))

    def test_default_origin_allowlist_is_loopback_only(self):
        origins = mcp_http.DEFAULT_ALLOWED_ORIGINS
        for allowed in (
            "http://localhost:6274",
            "https://localhost:6274",
            "http://127.0.0.1:3000",
            "https://127.0.0.1",
            "http://[::1]:3000",
        ):
            with self.subTest(origin=allowed):
                self.assertTrue(mcp_http.origin_is_allowed(allowed, origins))
        for rejected in (
            "http://evil.example",
            "https://localhost.evil.example",
            "http://127.0.0.1.evil.example",
            "null",
            "file://",
            "",
        ):
            with self.subTest(origin=rejected):
                self.assertFalse(mcp_http.origin_is_allowed(rejected, origins))

    def test_origin_scheme_wildcards_do_not_open_http(self):
        self.assertFalse(
            mcp_http.origin_is_allowed("https://evil.example", ["https://*"])
        )
        self.assertFalse(
            mcp_http.origin_is_allowed("http://evil.example", ["http://*"])
        )
        self.assertTrue(mcp_http.origin_is_allowed("vscode://abc", ["vscode://*"]))
        self.assertTrue(
            mcp_http.origin_is_allowed(
                "https://mcp.example.com", ["https://mcp.example.com"]
            )
        )

    def test_bearer_header_validation(self):
        self.assertTrue(mcp_http.bearer_is_valid([f"Bearer {TOKEN}"], TOKEN))
        self.assertTrue(mcp_http.bearer_is_valid([f"bearer {TOKEN}"], TOKEN))
        self.assertFalse(mcp_http.bearer_is_valid([], TOKEN))
        self.assertFalse(mcp_http.bearer_is_valid([f"Basic {TOKEN}"], TOKEN))
        self.assertFalse(mcp_http.bearer_is_valid([f"Bearer {TOKEN}x"], TOKEN))
        self.assertFalse(mcp_http.bearer_is_valid([f"Bearer {TOKEN[:-1]}"], TOKEN))
        self.assertFalse(mcp_http.bearer_is_valid(["Bearer "], TOKEN))
        self.assertFalse(
            mcp_http.bearer_is_valid([f"Bearer {TOKEN}", f"Bearer {TOKEN}"], TOKEN)
        )

    def test_allowlist_entry_validation(self):
        valid_hosts = (
            "mcp.example.com",
            "mcp.example.com:8443",
            "mcp.example.com:*",
            "[::1]:*",
        )
        for entry in valid_hosts:
            with self.subTest(host=entry):
                self.assertEqual(
                    mcp_http._clean_allowlist([entry], kind="host"), (entry,)
                )
        for bad in (
            "",
            "bad host",
            "https://mcp.example.com",
            "*",
            "*.example.com:*",
            "a/b",
        ):
            with self.subTest(host=bad), self.assertRaises(mcp_http.ConfigError):
                mcp_http._clean_allowlist([bad], kind="host")
        for entry in (
            "https://mcp.example.com",
            "http://localhost:*",
            "vscode://*",
        ):
            with self.subTest(origin=entry):
                self.assertEqual(
                    mcp_http._clean_allowlist([entry], kind="origin"), (entry,)
                )
        for bad in (
            "",
            "mcp.example.com",
            "https://*",
            "http://*",
            "https://x.test/path",
            "http://a b",
        ):
            with self.subTest(origin=bad), self.assertRaises(mcp_http.ConfigError):
                mcp_http._clean_allowlist([bad], kind="origin")

    def test_build_app_validates_configuration_before_importing_optional_deps(self):
        # These checks must work in the stdlib-only environment too: validation
        # happens before mcp/starlette/uvicorn are imported.
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.build_app(token="short")
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.build_app(token=TOKEN, path="/healthz")
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.build_app(token=TOKEN, allowed_hosts=[])
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.build_app(token=TOKEN, allowed_origins=[])
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.build_app(token=TOKEN, rate_limit=-1)
        with self.assertRaises(mcp_http.ConfigError):
            mcp_http.build_app(token=TOKEN, rate_window=0)

    @unittest.skipIf(HTTP_DEPS, "optional MCP dependencies are installed")
    def test_build_app_without_dependencies_explains_how_to_install(self):
        with self.assertRaises(ImportError) as caught:
            mcp_http.build_app(token=TOKEN)
        self.assertIn("requirements-mcp.txt", str(caught.exception))


# ---------------------------------------------------------------------------
# Fixed-window rate limiter (stdlib only)
# ---------------------------------------------------------------------------


class FixedWindowRateLimiterTest(unittest.TestCase):
    def test_allows_the_limit_then_denies_and_recovers(self):
        now = [100.0]
        limiter = mcp_http.FixedWindowRateLimiter(
            limit=2, window_seconds=10.0, clock=lambda: now[0]
        )
        first = limiter.check("1.2.3.4")
        second = limiter.check("1.2.3.4")
        third = limiter.check("1.2.3.4")
        self.assertTrue(first.allowed)
        self.assertEqual((first.limit, first.remaining), (2, 1))
        self.assertTrue(second.allowed)
        self.assertEqual((second.limit, second.remaining), (2, 0))
        self.assertFalse(third.allowed)
        self.assertEqual(third.remaining, 0)
        self.assertAlmostEqual(third.retry_after, 10.0)

        now[0] = 104.0
        denied = limiter.check("1.2.3.4")
        self.assertFalse(denied.allowed)
        self.assertAlmostEqual(denied.retry_after, 6.0)

        now[0] = 110.0  # window elapsed exactly
        recovered = limiter.check("1.2.3.4")
        self.assertTrue(recovered.allowed)
        self.assertEqual(recovered.remaining, 1)

    def test_clients_are_limited_independently(self):
        limiter = mcp_http.FixedWindowRateLimiter(limit=1, window_seconds=60.0)
        self.assertTrue(limiter.check("10.0.0.1").allowed)
        self.assertFalse(limiter.check("10.0.0.1").allowed)
        self.assertTrue(limiter.check("10.0.0.2").allowed)
        self.assertEqual(limiter.tracked_clients(), 2)

    def test_client_table_is_bounded_and_pruned(self):
        now = [0.0]
        limiter = mcp_http.FixedWindowRateLimiter(
            limit=5, window_seconds=10.0, max_clients=2, clock=lambda: now[0]
        )
        limiter.check("a")
        limiter.check("b")
        limiter.check("c")  # evicts the oldest window when full
        self.assertLessEqual(limiter.tracked_clients(), 2)
        now[0] = 11.0
        limiter.check("d")  # expired entries are pruned first
        self.assertLessEqual(limiter.tracked_clients(), 2)

    def test_invalid_settings_are_rejected(self):
        with self.assertRaises(ValueError):
            mcp_http.FixedWindowRateLimiter(limit=0)
        with self.assertRaises(ValueError):
            mcp_http.FixedWindowRateLimiter(limit=-1)
        with self.assertRaises(ValueError):
            mcp_http.FixedWindowRateLimiter(limit=1, window_seconds=0)
        with self.assertRaises(ValueError):
            mcp_http.FixedWindowRateLimiter(limit=1, max_clients=0)
        with self.assertRaises(ValueError):
            mcp_http.FixedWindowRateLimiter(limit=True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Packaging metadata (stdlib tomllib, runs everywhere)
# ---------------------------------------------------------------------------


class PackagingMetadataTest(unittest.TestCase):
    def _pyproject(self) -> dict:
        return json.loads(json.dumps(_load_toml(ROOT / "pyproject.toml")))

    def test_project_metadata_and_entry_points(self):
        project = self._pyproject()["project"]
        self.assertEqual(project["name"], "swarmholler")
        self.assertEqual(project["version"], "0.2.0")
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["scripts"]["swarmholler-mcp"], "mcp_server:main")
        self.assertEqual(project["scripts"]["swarmholler-http"], "mcp_http:main")
        mcp_extra = project["optional-dependencies"]["mcp"]
        requirements = [
            line.strip()
            for line in (ROOT / "requirements-mcp.txt")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(mcp_extra, requirements)
        self.assertIn("mcp==2.4.0", mcp_extra)

    def test_py_modules_matches_top_level_runtime_modules(self):
        listed = set(self._pyproject()["tool"]["setuptools"]["py-modules"])
        actual = {
            path.stem
            for path in ROOT.glob("*.py")
            if not path.name.startswith("test_") and path.name != "__init__.py"
        }
        self.assertEqual(
            actual,
            listed,
            "pyproject.toml [tool.setuptools] py-modules is out of sync with the "
            "top-level runtime modules; add/remove the missing name(s)",
        )
        self.assertIn("mcp_http", listed)
        self.assertIn("mcp_server", listed)

    def test_declared_data_files_exist(self):
        data_files = self._pyproject()["tool"]["setuptools"]["data-files"]
        self.assertTrue(data_files)
        for destination, paths in data_files.items():
            self.assertTrue(destination.startswith("share/swarmholler"))
            for relative in paths:
                self.assertTrue((ROOT / relative).is_file(), relative)
        self.assertIn(
            "skills/swarmholler/SKILL.md",
            data_files["share/swarmholler/skills/swarmholler"],
        )

    def test_entry_point_callables_are_resolvable(self):
        scripts = self._pyproject()["project"]["scripts"]
        self.assertTrue(callable(mcp_http.main))
        if not HTTP_DEPS:
            return
        for target in scripts.values():
            module_name, function_name = target.split(":", 1)
            module = importlib.import_module(module_name)
            self.assertTrue(callable(getattr(module, function_name, None)), target)


def _load_toml(path: Path) -> dict:
    try:
        import tomllib
    except ImportError:  # Python 3.10 and older; the project requires 3.11+
        raise unittest.SkipTest("tomllib requires Python 3.11+")
    with path.open("rb") as handle:
        return tomllib.load(handle)


# ---------------------------------------------------------------------------
# CLI validation (no optional deps needed for the error paths)
# ---------------------------------------------------------------------------


class CLIValidationTest(unittest.TestCase):
    def test_parser_defaults(self):
        args = mcp_http.build_parser().parse_args([])
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, mcp_http.DEFAULT_PORT)
        self.assertEqual(args.path, "/mcp")
        self.assertIsNone(args.token)
        self.assertFalse(args.allow_remote)
        self.assertEqual(args.rate_limit, mcp_http.DEFAULT_RATE_LIMIT)
        self.assertEqual(args.rate_window, mcp_http.DEFAULT_RATE_WINDOW)
        self.assertFalse(args.json_response)
        self.assertFalse(args.trust_proxy)

        args = mcp_http.build_parser().parse_args(
            [
                "--host",
                "0.0.0.0",
                "--port",
                "0",
                "--path",
                "/rpc/",
                "--allow-remote",
                "--allowed-host",
                "mcp.example.com",
                "--allowed-host",
                "mcp.example.com:*",
                "--allowed-origin",
                "https://mcp.example.com",
                "--rate-limit",
                "5",
                "--rate-window",
                "2.5",
                "--json-response",
                "--trust-proxy",
                "--log-level",
                "warning",
            ]
        )
        self.assertEqual(args.port, 0)
        self.assertEqual(args.allowed_host, ["mcp.example.com", "mcp.example.com:*"])
        self.assertEqual(args.allowed_origin, ["https://mcp.example.com"])
        self.assertTrue(args.allow_remote)
        self.assertTrue(args.json_response)
        self.assertTrue(args.trust_proxy)

    def _run_main(self, argv: list[str], env: dict[str, str] | None = None):
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, env or {}, clear=False),
            contextlib.redirect_stderr(stderr),
            self.assertRaises(SystemExit) as caught,
        ):
            mcp_http.main(argv)
        return caught.exception.code, stderr.getvalue()

    def test_main_rejects_absent_and_short_tokens(self):
        with mock.patch.dict(os.environ, {mcp_http.TOKEN_ENV: ""}, clear=False):
            code, message = self._run_main([])
        self.assertEqual(code, 2)
        self.assertIn("token", message.lower())

        secret = "tiny-token-12"
        self.assertLess(len(secret), mcp_http.MIN_TOKEN_LENGTH)
        with mock.patch.dict(os.environ, {mcp_http.TOKEN_ENV: ""}, clear=False):
            code, message = self._run_main(["--token", secret])
        self.assertEqual(code, 2)
        self.assertIn("at least 16", message)
        self.assertNotIn(secret, message)

    def test_main_refuses_non_loopback_bind_without_allow_remote(self):
        code, message = self._run_main(
            ["--token", TOKEN, "--host", "0.0.0.0", "--port", "8765"]
        )
        self.assertEqual(code, 2)
        self.assertIn("--allow-remote", message)

    def test_main_rejects_bad_path_port_and_allowlists_before_serving(self):
        cases = (
            ["--token", TOKEN, "--path", "/healthz"],
            ["--token", TOKEN, "--port", "70000"],
            ["--token", TOKEN, "--allowed-host", "*"],
            ["--token", TOKEN, "--allowed-origin", "https://*"],
            ["--token", TOKEN, "--rate-limit", "5", "--rate-window", "0"],
        )
        for argv in cases:
            with self.subTest(argv=argv):
                code, _message = self._run_main(argv)
                self.assertEqual(code, 2)

    @unittest.skipIf(HTTP_DEPS, "optional MCP dependencies are installed")
    def test_main_without_optional_deps_reports_install_hint(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = mcp_http.main(["--token", TOKEN, "--port", "8765"])
        self.assertEqual(code, 2)
        self.assertIn("requirements-mcp.txt", stderr.getvalue())


# ---------------------------------------------------------------------------
# Full HTTP transport tests (need mcp, starlette, uvicorn)
# ---------------------------------------------------------------------------


@unittest.skipUnless(HTTP_DEPS, SKIP_HTTP)
class HTTPTransportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        temp_root = Path(self._tmp.name)
        self.downloads = temp_root / "downloads"
        self.state = temp_root / "state"
        self._env = mock.patch.dict(
            os.environ,
            {
                "SWARMHOLLER_DOWNLOAD_DIR": str(self.downloads),
                "SWARMHOLLER_STATE_DIR": str(self.state),
                "SWARMHOLLER_MAX_DOWNLOADS": "1",
                "SWARMHOLLER_SMTP_PASSWORD": "super-secret-probe",
            },
            clear=False,
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    @contextlib.contextmanager
    def _running_app(self, **kwargs):
        kwargs.setdefault("token", TOKEN)
        app = mcp_http.build_app(**kwargs)
        with run_test_server(app) as port:
            yield port, app

    def _post(
        self,
        port: int,
        payload: dict,
        *,
        token: str | None = TOKEN,
        headers: dict[str, str] | None = None,
        host: str | None = None,
        origin: str | None = None,
    ):
        merged = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if token is not None:
            merged["Authorization"] = f"Bearer {token}"
        if host is not None:
            merged["Host"] = host
        if origin is not None:
            merged["Origin"] = origin
        merged.update(headers or {})
        return http_request(
            port,
            "POST",
            "/mcp",
            headers=merged,
            body=json.dumps(payload).encode("utf-8"),
        )

    def _initialize(self, port: int, **kwargs):
        return self._post(port, INITIALIZE, **kwargs)

    # -- health ---------------------------------------------------------

    def test_healthz_is_public_read_only_and_does_not_leak_secrets(self):
        with self._running_app() as (port, _app):
            status, headers, body = http_request(port, "GET", "/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("content-type"), "application/json")
            self.assertEqual(headers.get("cache-control"), "no-store")
            data = json.loads(body)
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["service"], "swarmholler")
            self.assertEqual(data["transport"], "streamable-http")
            self.assertEqual(data["mcp_endpoint"], "/mcp")
            self.assertNotIn(TOKEN, body.decode("utf-8"))
            self.assertNotIn("super-secret-probe", body.decode("utf-8"))
            self.assertNotIn("authorization", {key.lower() for key in data})

            status, _headers, body = http_request(port, "HEAD", "/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(body, b"")

            status, _headers, _body = http_request(port, "POST", "/healthz")
            self.assertEqual(status, 405)

            # The Host allowlist also protects the health route.
            status, _headers, _body = http_request(
                port, "GET", "/healthz", host="evil.example"
            )
            self.assertEqual(status, 421)

    # -- auth -----------------------------------------------------------

    def test_bearer_auth_missing_wrong_and_correct(self):
        with self._running_app() as (port, _app):
            status, headers, body = self._initialize(port, token=None)
            self.assertEqual(status, 401)
            self.assertIn("bearer", headers.get("www-authenticate", "").lower())
            self.assertEqual(json.loads(body)["error"], "unauthorized")
            self.assertNotIn(TOKEN, body.decode("utf-8"))

            cases = (
                {"Authorization": f"Bearer {'x' * len(TOKEN)}"},
                {"Authorization": f"Bearer {TOKEN}x"},
                {"Authorization": f"Bearer {TOKEN[:-1]}"},
                {"Authorization": f"Basic {TOKEN}"},
                {"Authorization": TOKEN},
                {"Authorization": "Bearer "},
            )
            for extra_headers in cases:
                with self.subTest(headers=extra_headers):
                    status, _headers, body = self._initialize(
                        port, token=None, headers=extra_headers
                    )
                    self.assertEqual(status, 401)
                    self.assertEqual(json.loads(body)["error"], "unauthorized")

            status, headers, body = self._initialize(port)
            self.assertEqual(status, 200)
            messages = rpc_messages(headers, body)
            result = next(
                message["result"] for message in messages if "result" in message
            )
            self.assertEqual(result["serverInfo"]["name"], "swarmholler")
            self.assertIn("mcp-session-id", headers)
            self.assertTrue(headers["mcp-session-id"])

    # -- allowlists -----------------------------------------------------

    def test_default_host_and_origin_allowlist(self):
        with self._running_app() as (port, _app):
            status, _headers, body = self._initialize(port, host="evil.example")
            self.assertEqual(status, 421)
            self.assertEqual(json.loads(body)["error"], "invalid_host")

            status, _headers, _body = self._initialize(
                port, host=f"127.0.0.1.evil.example:{port}"
            )
            self.assertEqual(status, 421)

            status, _headers, body = self._initialize(
                port, origin="http://evil.example"
            )
            self.assertEqual(status, 403)
            self.assertEqual(json.loads(body)["error"], "invalid_origin")

            status, _headers, _body = self._initialize(port, origin="null")
            self.assertEqual(status, 403)

            for host in (f"localhost:{port}", f"[::1]:{port}", "127.0.0.1"):
                with self.subTest(host=host):
                    status, _headers, _body = self._initialize(port, host=host)
                    self.assertEqual(status, 200)

            for origin in (
                f"http://localhost:{port}",
                "https://127.0.0.1:9443",
                "http://127.0.0.1",
            ):
                with self.subTest(origin=origin):
                    status, headers, _body = self._initialize(port, origin=origin)
                    self.assertEqual(status, 200)
                    # Allowing an Origin does not open CORS: no ACAO header.
                    self.assertNotIn("access-control-allow-origin", headers)

    def test_configurable_allowlists_add_hosts_and_origins(self):
        hosts = mcp_http.DEFAULT_ALLOWED_HOSTS + ("mcp.example.com", "internal.test:*")
        origins = mcp_http.DEFAULT_ALLOWED_ORIGINS + ("https://mcp.example.com",)
        with self._running_app(allowed_hosts=hosts, allowed_origins=origins) as (
            port,
            _app,
        ):
            status, _headers, _body = self._initialize(
                port,
                host="mcp.example.com",
                origin="https://mcp.example.com",
            )
            self.assertEqual(status, 200)

            status, _headers, _body = self._initialize(port, host="internal.test:9443")
            self.assertEqual(status, 200)

            status, _headers, body = self._initialize(port, host="other.test:9443")
            self.assertEqual(status, 421)
            self.assertEqual(json.loads(body)["error"], "invalid_host")

            status, _headers, body = self._initialize(
                port,
                host="mcp.example.com",
                origin="https://other.test",
            )
            self.assertEqual(status, 403)
            self.assertEqual(json.loads(body)["error"], "invalid_origin")

    # -- rate limit -----------------------------------------------------

    def test_rate_limit_returns_429_json_and_health_is_exempt(self):
        with self._running_app(rate_limit=3, rate_window=60.0) as (port, _app):
            # Failed auth counts too: the limiter runs before the token check.
            self.assertEqual(self._initialize(port, token=None)[0], 401)
            self.assertEqual(
                self._initialize(port, token="wrong-token-0123456789")[0], 401
            )
            self.assertEqual(self._initialize(port)[0], 200)

            status, headers, body = self._initialize(port)
            self.assertEqual(status, 429)
            payload = json.loads(body)
            self.assertEqual(payload["error"], "rate_limited")
            self.assertGreaterEqual(payload["retry_after"], 1)
            self.assertLessEqual(payload["retry_after"], 60)
            self.assertEqual(
                headers.get("content-type"), "application/json; charset=utf-8"
            )
            self.assertEqual(headers.get("retry-after"), str(payload["retry_after"]))
            self.assertNotIn(TOKEN, body.decode("utf-8"))

            # Health checks do not consume or get blocked by the rate limit.
            for _ in range(3):
                self.assertEqual(http_request(port, "GET", "/healthz")[0], 200)

    # -- MCP protocol over the raw endpoint -----------------------------

    def test_raw_json_response_initialize_list_tools_and_call(self):
        with self._running_app(json_response=True) as (port, _app):
            status, headers, body = self._initialize(port)
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("content-type"), "application/json")
            session_id = headers["mcp-session-id"]
            result = json.loads(body)["result"]
            self.assertEqual(result["serverInfo"]["name"], "swarmholler")
            self.assertIn("tools", result["capabilities"])

            session_headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {TOKEN}",
                "mcp-session-id": session_id,
                "mcp-protocol-version": PROTOCOL_VERSION,
            }
            status, _headers, body = http_request(
                port,
                "POST",
                "/mcp",
                headers=session_headers,
                body=json.dumps(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"}
                ),
            )
            self.assertEqual(status, 202)

            status, _headers, body = http_request(
                port,
                "POST",
                "/mcp",
                headers=session_headers,
                body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            )
            self.assertEqual(status, 200)
            tools = json.loads(body)["result"]["tools"]
            self.assertIn("library_status", {tool["name"] for tool in tools})
            self.assertIn("get_download", {tool["name"] for tool in tools})

            status, _headers, body = http_request(
                port,
                "POST",
                "/mcp",
                headers=session_headers,
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "library_status", "arguments": {}},
                    }
                ),
            )
            self.assertEqual(status, 200)
            result = json.loads(body)["result"]
            self.assertFalse(result["isError"])
            data = result["structuredContent"]
            self.assertEqual(data["status"], "ok")
            self.assertEqual(
                data["downloads"]["directory"], str(self.downloads.resolve())
            )
            self.assertEqual(
                data["downloads"]["state_directory"], str(self.state.resolve())
            )
            self.assertNotIn("super-secret-probe", json.dumps(data))

            status, _headers, _body = http_request(
                port, "DELETE", "/mcp", headers=session_headers
            )
            self.assertEqual(status, 200)

    # -- MCP client SDK end to end --------------------------------------

    def test_sdk_client_initialize_list_tools_and_call(self):
        with self._running_app() as (port, _app):
            url = f"http://127.0.0.1:{port}/mcp"

            async def scenario():
                async with (
                    httpx2.AsyncClient(
                        headers={"Authorization": f"Bearer {TOKEN}"}, timeout=20
                    ) as client,
                    streamable_http_client(url, http_client=client) as (
                        read_stream,
                        write_stream,
                    ),
                    ClientSession(read_stream, write_stream) as session,
                ):
                    init = await session.initialize()
                    self.assertEqual(init.protocol_version, PROTOCOL_VERSION)
                    self.assertIn("get_book", init.instructions)
                    self.assertIn("send_to_kindle", init.instructions)

                    listed = await session.list_tools()
                    names = {tool.name for tool in listed.tools}
                    self.assertIn("library_status", names)
                    self.assertIn("get_download", names)

                    result = await session.call_tool("library_status", {})
                    self.assertFalse(result.is_error)
                    data = result.structured_content
                    self.assertEqual(data["status"], "ok")
                    self.assertEqual(
                        data["downloads"]["directory"],
                        str(self.downloads.resolve()),
                    )
                    self.assertEqual(
                        data["downloads"]["state_directory"],
                        str(self.state.resolve()),
                    )
                    self.assertNotIn("super-secret-probe", json.dumps(data))

            asyncio.run(scenario())

    def test_sdk_client_without_token_is_rejected(self):
        with self._running_app() as (port, _app):
            url = f"http://127.0.0.1:{port}/mcp"

            async def scenario():
                async with (
                    httpx2.AsyncClient(timeout=20) as client,
                    streamable_http_client(url, http_client=client) as (
                        read_stream,
                        write_stream,
                    ),
                    ClientSession(read_stream, write_stream) as session,
                ):
                    with self.assertRaises(Exception) as caught:
                        await session.initialize()
                    return caught.exception

            error = asyncio.run(scenario())
            self.assertIsNotNone(error)


@unittest.skipUnless(HTTP_DEPS, SKIP_HTTP)
class CLIMainWiringTest(unittest.TestCase):
    """Exercise ``main`` without binding a socket by faking uvicorn.Server."""

    class _FakeServer:
        last = None

        def __init__(self, config):
            self.config = config
            self.ran = False
            type(self).last = self

        def run(self):
            self.ran = True

    def _run_main(self, argv: list[str], env: dict[str, str] | None = None):
        stderr = io.StringIO()
        fake = self._FakeServer
        fake.last = None
        with (
            mock.patch.dict(os.environ, env or {}, clear=False),
            mock.patch.object(
                mcp_http, "build_app", return_value=object()
            ) as build_app,
            mock.patch("uvicorn.Server", fake),
            contextlib.redirect_stderr(stderr),
        ):
            code = mcp_http.main(argv)
        return code, stderr.getvalue(), build_app.call_args, fake.last

    def test_cli_token_and_defaults(self):
        code, stderr, build_call, server = self._run_main(
            ["--token", TOKEN, "--port", "9123"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(build_call.args, (None,))
        kwargs = build_call.kwargs
        self.assertEqual(kwargs["token"], TOKEN)
        self.assertEqual(kwargs["path"], "/mcp")
        self.assertEqual(kwargs["allowed_hosts"], mcp_http.DEFAULT_ALLOWED_HOSTS)
        self.assertEqual(kwargs["allowed_origins"], mcp_http.DEFAULT_ALLOWED_ORIGINS)
        self.assertEqual(kwargs["rate_limit"], mcp_http.DEFAULT_RATE_LIMIT)
        self.assertEqual(kwargs["rate_window"], mcp_http.DEFAULT_RATE_WINDOW)
        self.assertFalse(kwargs["json_response"])

        self.assertTrue(server.ran)
        self.assertEqual(server.config.host, "127.0.0.1")
        self.assertEqual(server.config.port, 9123)
        self.assertFalse(server.config.proxy_headers)
        self.assertEqual(server.config.lifespan, "on")
        self.assertIn("http://127.0.0.1:9123/mcp", stderr)
        self.assertIn("--token is visible", stderr)
        # Secrets must never appear in logs.
        self.assertNotIn(TOKEN, stderr)

    def test_env_token_and_flags_are_forwarded(self):
        env_token = "env-token-0123456789abcdef"
        code, stderr, build_call, server = self._run_main(
            [
                "--port",
                "9124",
                "--path",
                "/rpc/",
                "--allowed-host",
                "mcp.example.com",
                "--allowed-origin",
                "https://mcp.example.com",
                "--rate-limit",
                "7",
                "--rate-window",
                "2.5",
                "--json-response",
                "--trust-proxy",
            ],
            env={mcp_http.TOKEN_ENV: env_token},
        )
        self.assertEqual(code, 0)
        kwargs = build_call.kwargs
        self.assertEqual(kwargs["token"], env_token)
        self.assertEqual(kwargs["path"], "/rpc")
        self.assertEqual(kwargs["rate_limit"], 7)
        self.assertEqual(kwargs["rate_window"], 2.5)
        self.assertTrue(kwargs["json_response"])
        self.assertIn("mcp.example.com", kwargs["allowed_hosts"])
        self.assertIn("https://mcp.example.com", kwargs["allowed_origins"])
        # The default loopback entries must remain present alongside extras.
        for default_host in mcp_http.DEFAULT_ALLOWED_HOSTS:
            self.assertIn(default_host, kwargs["allowed_hosts"])
        self.assertTrue(server.config.proxy_headers)
        self.assertEqual(server.config.port, 9124)
        self.assertIn("http://127.0.0.1:9124/rpc", stderr)
        self.assertNotIn("--token is visible", stderr)
        self.assertNotIn(env_token, stderr)

    def test_allow_remote_warns_and_binds_requested_host(self):
        code, stderr, build_call, server = self._run_main(
            [
                "--token",
                TOKEN,
                "--host",
                "0.0.0.0",
                "--port",
                "9125",
                "--allow-remote",
                "--allowed-host",
                "mcp.example.com",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(build_call.kwargs["allowed_hosts"][-1], "mcp.example.com")
        self.assertEqual(server.config.host, "0.0.0.0")
        self.assertIn("warning: binding non-loopback", stderr)
        self.assertIn("TLS", stderr)
        self.assertIn("http://0.0.0.0:9125/mcp", stderr)
        self.assertNotIn(TOKEN, stderr)

    def test_allow_remote_without_allowed_host_warns_loopback_only_allowlist(self):
        code, stderr, build_call, server = self._run_main(
            ["--token", TOKEN, "--host", "0.0.0.0", "--allow-remote", "--port", "9126"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            build_call.kwargs["allowed_hosts"], mcp_http.DEFAULT_ALLOWED_HOSTS
        )
        self.assertIn("Host allowlist still contains only loopback", stderr)
        self.assertEqual(server.config.host, "0.0.0.0")


if __name__ == "__main__":
    unittest.main()
