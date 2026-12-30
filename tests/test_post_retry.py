# pyright: reportUnknownParameterType=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false, reportMissingParameterType=false
# pyright: reportUnknownArgumentType=false, reportPrivateUsage=false
"""Tests for the opt-in retry of idempotent POST requests, on all four clients.

A real local server is used because only a server shows what is sent again.
"""

from __future__ import annotations

import inspect
import io
import json
import threading
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest

from ladon.networking.async_client import AsyncHttpClient
from ladon.networking.async_curl_client import AsyncCurlHttpClient
from ladon.networking.circuit_breaker import CircuitState
from ladon.networking.client import HttpClient
from ladon.networking.config import HttpClientConfig
from ladon.networking.curl_client import CurlHttpClient
from ladon.networking.errors import RateLimitedError, RequestTimeoutError

SYNC_BACKENDS = ["requests", "curl"]
BACKENDS = SYNC_BACKENDS + ["httpx", "async_curl"]
HANG = "hang"


class _Server(ThreadingHTTPServer):
    """Answer each POST with the next step of a script and record it."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.script: list[int | str] = []
        self.bodies: list[bytes] = []
        self.targets: list[str] = []
        self.request_headers: list[dict[str, str]] = []
        self.release = threading.Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/search"

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a client that timed out has closed the connection


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        server = cast(_Server, self.server)
        length = int(self.headers.get("Content-Length", 0))
        server.bodies.append(self.rfile.read(length))
        server.targets.append(self.path)
        server.request_headers.append(
            {name.lower(): value for name, value in self.headers.items()}
        )
        step = server.script.pop(0) if server.script else 200
        if step == HANG:
            server.release.wait(5.0)
            step = 200
        self.send_response(int(step))
        self.send_header("Retry-After", "0")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Generator[_Server, None, None]:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    srv = _Server()
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    yield srv
    srv.release.set()
    srv.shutdown()
    srv.server_close()
    thread.join()


def _config(**kwargs: Any) -> HttpClientConfig:
    kwargs.setdefault("retries", 2)
    kwargs.setdefault("backoff_base_seconds", 0.01)
    return HttpClientConfig(**kwargs)


@asynccontextmanager
async def _client(
    backend: str, config: HttpClientConfig
) -> AsyncGenerator[Any, None]:
    """Open a client of the given backend and close it at the end."""
    if "curl" in backend:
        pytest.importorskip("curl_cffi")
    if backend in SYNC_BACKENDS:
        client: Any = (
            HttpClient(config)
            if backend == "requests"
            else CurlHttpClient(config, impersonate="chrome136")
        )
        with client:
            yield client
        return
    async_client: Any = (
        AsyncHttpClient(config)
        if backend == "httpx"
        else AsyncCurlHttpClient(config, impersonate="chrome136")
    )
    async with async_client:
        yield async_client


async def _send(client: Any, url: str, **kwargs: Any) -> Any:
    """POST with a sync or an async client."""
    result = client.post(url, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def _post(
    backend: str, config: HttpClientConfig, url: str, **kwargs: Any
) -> tuple[Any, CircuitState | None]:
    """POST once with a fresh client; return the result and breaker state."""
    async with _client(backend, config) as client:
        result = await _send(client, url, **kwargs)
        return result, client.circuit_state(url)


@pytest.fixture(params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


async def test_post_is_not_retried_by_default(backend, server) -> None:
    server.script = [503]
    result, _ = await _post(backend, _config(), server.url, data=b"q")
    assert result.ok
    assert result.meta["status_code"] == 503
    assert len(server.bodies) == 1


@pytest.mark.parametrize("key", ["json", "data"])
async def test_idempotent_post_sends_the_same_body_again(
    backend, server, key
) -> None:
    server.script = [503, 200]
    result, _ = await _post(
        backend, _config(), server.url, idempotent=True, **{key: {"q": "a"}}
    )
    assert result.ok
    assert result.meta["attempts"] == 2
    assert len(server.bodies) == 2
    assert server.bodies[0] == server.bodies[1]
    if key == "json":
        assert json.loads(server.bodies[1]) == {"q": "a"}
    else:
        assert server.bodies[1] == b"q=a"


async def test_idempotent_post_sends_the_same_request_again(
    backend, server
) -> None:
    server.script = [503, 200]
    result, _ = await _post(
        backend,
        _config(
            default_params={"site": "a"},
            default_headers={"X-Default": "d"},
            auth=("user", "pass"),
        ),
        server.url,
        data=b"q",
        params={"page": "2"},
        headers={"X-Call": "c"},
        idempotent=True,
    )
    assert result.ok
    assert len(server.targets) == 2
    assert server.targets[0] == server.targets[1]
    query = parse_qs(urlsplit(server.targets[1]).query)
    assert query == {"site": ["a"], "page": ["2"]}
    for headers in server.request_headers:
        assert headers["x-default"] == "d"
        assert headers["x-call"] == "c"
        assert headers["authorization"] == "Basic dXNlcjpwYXNz"


@pytest.mark.parametrize("retries", [0, 2])
async def test_exhausted_attempts_are_rate_limited(
    backend, server, retries
) -> None:
    server.script = [503] * (retries + 1)
    result, _ = await _post(
        backend,
        _config(retries=retries),
        server.url,
        data=b"q",
        idempotent=True,
    )
    assert isinstance(result.error, RateLimitedError)
    assert result.meta["attempts"] == retries + 1
    assert len(server.bodies) == retries + 1


@pytest.mark.parametrize(
    ("retry_on_status", "requests_sent"),
    [(frozenset({429, 503}), 1), (frozenset({502}), 2)],
)
async def test_502_is_retried_only_when_listed(
    backend, server, retry_on_status, requests_sent
) -> None:
    server.script = [502]
    result, _ = await _post(
        backend,
        _config(retry_on_status=retry_on_status),
        server.url,
        data=b"q",
        idempotent=True,
    )
    assert result.ok
    assert len(server.bodies) == requests_sent


@pytest.mark.parametrize(
    ("idempotent", "requests_sent"), [(None, 1), (True, 2)]
)
async def test_read_timeout(backend, server, idempotent, requests_sent) -> None:
    server.script = [HANG]
    result, _ = await _post(
        backend,
        _config(),
        server.url,
        data=b"q",
        timeout=0.5,
        idempotent=idempotent,
    )
    if idempotent:
        assert result.ok
    else:
        assert isinstance(result.error, RequestTimeoutError)
    assert len(server.bodies) == requests_sent


@pytest.mark.parametrize(
    ("idempotent", "requests_sent"), [(None, 2), (False, 1)]
)
async def test_config_default_and_per_call_override(
    backend, server, idempotent, requests_sent
) -> None:
    server.script = [503]
    result, _ = await _post(
        backend,
        _config(idempotent_post=True),
        server.url,
        data=b"q",
        idempotent=idempotent,
    )
    assert result.ok
    assert len(server.bodies) == requests_sent


async def test_circuit_breaker_stays_closed_after_a_recovery(
    backend, server
) -> None:
    server.script = [503, 200]
    result, state = await _post(
        backend,
        _config(circuit_breaker_failure_threshold=1),
        server.url,
        data=b"q",
        idempotent=True,
    )
    assert result.ok
    assert result.meta["status_code"] == 200
    assert len(server.bodies) == 2
    assert state is CircuitState.CLOSED


async def test_circuit_breaker_counts_the_whole_sequence(
    backend, server
) -> None:
    server.script = [503] * 6
    config = _config(circuit_breaker_failure_threshold=2)
    async with _client(backend, config) as client:
        for requests_sent, state in [
            (3, CircuitState.CLOSED),
            (6, CircuitState.OPEN),
        ]:
            await _send(client, server.url, data=b"q", idempotent=True)
            assert len(server.bodies) == requests_sent
            assert client.circuit_state(server.url) is state


def _generator() -> Generator[bytes, None, None]:
    yield b"q"


async def _async_generator() -> AsyncGenerator[bytes, None]:
    yield b"q"


@pytest.mark.parametrize(
    "make_body", [lambda: io.BytesIO(b"q"), _generator, _async_generator]
)
@pytest.mark.parametrize("from_config", [False, True])
@pytest.mark.parametrize("retries", [0, 2])
async def test_one_shot_body_is_refused(
    backend, server, make_body, from_config, retries
) -> None:
    with pytest.raises(ValueError, match="only once"):
        await _post(
            backend,
            _config(retries=retries, idempotent_post=from_config),
            server.url,
            data=make_body(),
            idempotent=None if from_config else True,
        )
    assert server.bodies == []


@pytest.mark.parametrize("backend", SYNC_BACKENDS)
async def test_one_shot_body_is_allowed_without_retry(backend, server) -> None:
    result, _ = await _post(
        backend,
        _config(idempotent_post=True),
        server.url,
        data=io.BytesIO(b"q"),
        idempotent=False,
    )
    assert result.ok
    assert server.bodies == [b"q"]
