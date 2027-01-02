# pyright: reportUnknownParameterType=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false, reportMissingParameterType=false
# pyright: reportUnknownArgumentType=false, reportPrivateUsage=false
"""Tests for the response that ``AsyncCurlHttpClient.download()`` returns."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytest.importorskip("curl_cffi")

from ladon.networking.async_curl_client import AsyncCurlHttpClient
from ladon.networking.config import HttpClientConfig

BODY = b"first\nsecond\nthird\n"


async def _answer(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(BODY), BODY)
        )
        await writer.drain()
    finally:
        writer.close()


async def _read_content(response: Any) -> None:
    assert b"".join([c async for c in response.aiter_content()]) == BODY


async def _read_lines(response: Any) -> None:
    assert [line async for line in response.aiter_lines()] == BODY.splitlines()


@pytest.mark.parametrize("read", [_read_content, _read_lines])
async def test_download_body_is_read_with_the_async_iterators(
    monkeypatch: pytest.MonkeyPatch, read: Any
) -> None:
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    async with asyncio.timeout(10):
        server = await asyncio.start_server(_answer, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
        config = HttpClientConfig(timeout_seconds=5.0)

        async with server:
            async with AsyncCurlHttpClient(
                config, impersonate="chrome136"
            ) as http:
                result = await http.download(url)
                assert result.ok, result.error
                response: Any = result.value
                try:
                    await read(response)
                finally:
                    await response.aclose()
