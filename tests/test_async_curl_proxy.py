# pyright: reportUnknownParameterType=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false, reportMissingParameterType=false
# pyright: reportUnknownArgumentType=false, reportPrivateUsage=false
"""Tests for the proxy that ``AsyncCurlHttpClient`` uses for each request.

Real local proxies are used because only a proxy shows what went through it.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Generator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import urlsplit

import pytest

pytest.importorskip("curl_cffi")

from ladon.networking.async_curl_client import AsyncCurlHttpClient
from ladon.networking.config import HttpClientConfig

# Reserved name that never resolves: nothing succeeds without a proxy.
TARGET = "http://example.invalid"


class _Server(ThreadingHTTPServer):
    """Record each request; serves as a proxy or as a target."""

    daemon_threads = True
    # Many clients connect at once.
    request_queue_size = 64

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.targets: list[str] = []
        self.script: list[int] = []
        self.delay = 0.0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    @property
    def paths(self) -> list[str]:
        return [urlsplit(target).path for target in self.targets]

    @property
    def proxy(self) -> dict[str, str]:
        return {"http": self.url}

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a client may close a connection early


class _Handler(BaseHTTPRequestHandler):
    # Keep connections alive, so that reuse of one to another proxy is caught.
    protocol_version = "HTTP/1.1"

    def _answer(self) -> None:
        server = cast(_Server, self.server)
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        server.targets.append(self.path)
        time.sleep(server.delay)
        self.send_response(server.script.pop(0) if server.script else 200)
        self.send_header("Retry-After", "0")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_HEAD = do_POST = _answer

    def log_message(self, format: str, *args: Any) -> None:
        pass


class _Pool:
    """Round-robin pool that records what it hands out and what fails."""

    def __init__(self, *proxies: Mapping[str, str] | None) -> None:
        self.proxies = proxies
        self.chosen: list[Mapping[str, str] | None] = []
        self.failed: list[Mapping[str, str] | None] = []

    def next_proxy(self) -> Mapping[str, str] | None:
        proxy = self.proxies[len(self.chosen) % len(self.proxies)]
        self.chosen.append(proxy)
        return proxy

    def mark_failure(self, proxy: Mapping[str, str] | None) -> None:
        self.failed.append(proxy)


@pytest.fixture
def make_server(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Callable[[], _Server], None, None]:
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    started: list[tuple[_Server, threading.Thread]] = []

    def start() -> _Server:
        srv = _Server()
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        started.append((srv, thread))
        return srv

    yield start
    for srv, thread in started:
        srv.shutdown()
        srv.server_close()
        thread.join()


def _client(**kwargs: Any) -> AsyncCurlHttpClient:
    kwargs.setdefault("timeout_seconds", 5.0)
    return AsyncCurlHttpClient(
        HttpClientConfig(**kwargs), impersonate="chrome136"
    )


@pytest.mark.parametrize(
    ("method", "count"),
    [("get", 40), ("head", 16), ("post", 16), ("download", 16)],
)
async def test_concurrent_requests_use_their_own_proxy(
    make_server: Callable[[], _Server], method: str, count: int
) -> None:
    servers = [make_server(), make_server()]
    for srv in servers:
        srv.delay = 0.02
    pool = _Pool(*(srv.proxy for srv in servers))
    # The path of each request, in the order in which next_proxy() was called.
    order: list[str] = []

    async with _client(proxy_pool=pool) as client:

        async def send(path: str) -> None:
            # The task does not yield between this line and next_proxy(): with
            # no request interval the rate limiter returns at once. So both
            # lists grow in the same order.
            order.append(path)
            result = await getattr(client, method)(TARGET + path)
            assert result.ok, result.error
            if method == "download":
                await result.value.aclose()

        await asyncio.gather(*(send(f"/{i}") for i in range(count)))

    assert len(order) == len(pool.chosen) == count
    for srv in servers:
        expected = [
            p for p, c in zip(order, pool.chosen, strict=True) if c == srv.proxy
        ]
        assert sorted(srv.paths) == sorted(expected)


async def test_sequential_requests_alternate_between_proxies(
    make_server: Callable[[], _Server],
) -> None:
    first, second = make_server(), make_server()
    pool = _Pool(first.proxy, second.proxy)

    async with _client(proxy_pool=pool) as client:
        for i in range(6):
            result = await client.get(f"{TARGET}/{i}")
            assert result.ok, result.error

    assert first.paths == ["/0", "/2", "/4"]
    assert second.paths == ["/1", "/3", "/5"]


async def test_retry_goes_to_the_next_proxy_and_blames_the_used_one(
    make_server: Callable[[], _Server],
) -> None:
    first, second = make_server(), make_server()
    first.script = [429]
    pool = _Pool(first.proxy, second.proxy)

    async with _client(proxy_pool=pool, retries=1) as client:
        result = await client.get(TARGET + "/retry")

    assert result.ok, result.error
    assert result.meta["attempts"] == 2
    assert first.paths == ["/retry"]
    assert second.paths == ["/retry"]
    assert pool.failed == [first.proxy]


async def test_none_from_the_pool_connects_directly(
    make_server: Callable[[], _Server],
) -> None:
    proxy, target = make_server(), make_server()
    pool = _Pool(proxy.proxy, None)

    async with _client(proxy_pool=pool) as client:
        through_proxy = await client.get(TARGET + "/proxied")
        direct = await client.get(target.url + "/direct")

    assert through_proxy.ok, through_proxy.error
    assert direct.ok, direct.error
    assert proxy.paths == ["/proxied"]
    assert target.targets == ["/direct"]


async def test_configured_proxies_are_used_without_a_pool(
    make_server: Callable[[], _Server],
) -> None:
    proxy = make_server()

    async with _client(proxies=proxy.proxy) as client:
        result = await client.get(TARGET + "/static")

    assert result.ok, result.error
    assert proxy.targets == [TARGET + "/static"]
