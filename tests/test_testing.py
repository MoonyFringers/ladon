# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
# pyright: reportUnknownLambdaType=false, reportPrivateUsage=false
"""Tests for ``ladon.testing``."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from io import BytesIO
from types import MappingProxyType
from typing import Any, cast

import pytest

from ladon import (
    AsyncHttpClientProtocol,
    ChildListUnavailableError,
    Expansion,
    ExpansionNotReadyError,
    HttpClientConfig,
    PartialExpansionError,
    Ref,
    Result,
    SyncHttpClientProtocol,
    TransientNetworkError,
)
from ladon.networking.types import Err, Ok
from ladon.testing import (
    assert_atomic_expansion,
    async_assert_atomic_expansion,
)

PAGES = ["p1", "p2", "p3"]
FULL = ["p1/a", "p1/b", "p2/a", "p2/b", "p3/a", "p3/b"]


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.events: list[str] = []

    def _call(
        self, method: str, url: str, kwargs: dict[str, Any]
    ) -> Result[Any, Exception]:
        self.calls.append((method, url, kwargs))
        page = "".join((kwargs.get("params") or {}).values())
        return Ok([f"{url}{page}/a", f"{url}{page}/b"])

    def get_page(self, url: str) -> Result[Any, Exception]:
        return self.get(url)

    def get(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self._call("get", url, kwargs)

    def head(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self._call("head", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self._call("post", url, kwargs)

    def download(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self._call("download", url, kwargs)

    def close(self) -> None:
        self.events.append("close")

    def __enter__(self) -> FakeClient:
        self.events.append("enter")
        return self

    def __exit__(self, *_: object) -> None:
        self.events.append("exit")


class AsyncFakeClient:
    def __init__(self) -> None:
        self.sync = FakeClient()

    async def get(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self.sync.get(url, **kwargs)

    async def get_page(self, url: str) -> Result[Any, Exception]:
        return self.sync.get(url)

    async def head(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self.sync.head(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self.sync.post(url, **kwargs)

    async def download(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self.sync.download(url, **kwargs)

    async def aclose(self) -> None:
        self.sync.close()

    async def __aenter__(self) -> AsyncFakeClient:
        self.sync.__enter__()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.sync.__exit__()


Get = Callable[..., Awaitable[Result[Any, Exception]]]
# An expander is written once, as a coroutine over ``get``, and run both ways.
Body = Callable[[Get], Awaitable[Sequence[str | Ref[Any]]]]


class SyncExpander:
    def __init__(self, body: Body) -> None:
        self.body = body

    def expand(
        self, ref: object, client: SyncHttpClientProtocol
    ) -> Expansion[None, Ref[Any]]:
        async def get(url: str, **kwargs: Any) -> Result[Any, Exception]:
            return client.get(url, **kwargs)

        coroutine = self.body(get)
        try:
            cast(Any, coroutine).send(None)
        except StopIteration as stop:
            return _expansion(stop.value)
        raise RuntimeError("the body did not finish")


class AsyncBodyExpander:
    def __init__(self, body: Body) -> None:
        self.body = body

    async def expand(
        self, ref: object, client: AsyncHttpClientProtocol
    ) -> Expansion[None, Ref[Any]]:
        return _expansion(await self.body(client.get))


def _expansion(children: Sequence[str | Ref[Any]]) -> Expansion[None, Ref[Any]]:
    refs = [Ref(c, None) if isinstance(c, str) else c for c in children]
    return Expansion(record=None, child_refs=refs)


def _check_sync(body: Body) -> None:
    assert_atomic_expansion(SyncExpander(body), "ref", FakeClient())


def _check_async(body: Body) -> None:
    asyncio.run(
        async_assert_atomic_expansion(
            AsyncBodyExpander(body), "ref", AsyncFakeClient()
        )
    )


BOTH = pytest.mark.parametrize(
    "check", [_check_sync, _check_async], ids=["sync", "async"]
)
Check = Callable[[Body], None]


def _urls(result: Result[Any, Exception]) -> list[str]:
    return cast("list[str]", result.value)


async def _page(get: Get, url: str) -> list[str]:
    result = await get(url)
    if not result.ok:
        raise PartialExpansionError(url) from result.error
    return _urls(result)


async def raises_partial(get: Get) -> list[str]:
    return [child for url in PAGES for child in await _page(get, url)]


async def raises_unavailable(get: Get) -> list[str]:
    children: list[str] = []
    for url in PAGES:
        result = await get(url)
        if not result.ok:
            raise ChildListUnavailableError(url)
        children += _urls(result)
    return children


async def optional_request(get: Get) -> list[str]:
    await get("title")
    return await raises_partial(get)


async def retries_then_raises(get: Get) -> list[str]:
    children: list[str] = []
    for url in PAGES:
        result = await get(url)
        children += _urls(result) if result.ok else await _page(get, url)
    return children


@BOTH
@pytest.mark.parametrize(
    "body",
    [raises_partial, raises_unavailable, optional_request, retries_then_raises],
)
def test_good_expander_passes(check: Check, body: Body) -> None:
    check(body)


async def skips_a_page(get: Get) -> list[str]:
    children: list[str] = []
    for url in PAGES:
        result = await get(url)
        if result.ok:
            children += _urls(result)
    return children


async def retries_then_skips(get: Get) -> list[str]:
    children: list[str] = []
    for url in PAGES:
        result = await get(url)
        if not result.ok:
            result = await get(url)
        if result.ok:
            children += _urls(result)
    return children


async def stops_at_failed_page(get: Get) -> list[str]:
    children: list[str] = []
    for url in PAGES:
        result = await get(url)
        if not result.ok:
            break
        children += _urls(result)
    return children


async def skips_only_the_last_page(get: Get) -> list[str]:
    children = await _page(get, "p1") + await _page(get, "p2")
    result = await get("p3")
    return children + (_urls(result) if result.ok else [])


async def other_children(get: Get) -> list[str]:
    result = await get("p1")
    return _urls(result) if result.ok else ["x", "y"]


@BOTH
@pytest.mark.parametrize(
    "body, message",
    [
        (
            skips_a_page,
            "request 1 of 3 (GET p1) failed and the expander "
            "lost 2 of 6 children",
        ),
        (
            retries_then_skips,
            "request 1 of 3 (GET p1) failed and the expander "
            "lost 2 of 6 children",
        ),
        (
            stops_at_failed_page,
            "request 1 of 3 (GET p1) failed and the expander "
            "lost 6 of 6 children",
        ),
        (
            skips_only_the_last_page,
            "request 3 of 3 (GET p3) failed and the expander "
            "lost 2 of 6 children",
        ),
        (
            other_children,
            "request 1 of 1 (GET p1) failed and the expander "
            "lost 2 of 2 children",
        ),
    ],
)
def test_lost_children_fail(check: Check, body: Body, message: str) -> None:
    with pytest.raises(AssertionError) as caught:
        check(body)
    assert str(caught.value) == message


@BOTH
@pytest.mark.parametrize(
    "error", [KeyError, ExpansionNotReadyError, TransientNetworkError]
)
def test_another_exception_fails(check: Check, error: type[Exception]) -> None:
    async def body(get: Get) -> list[str]:
        await _page(get, "p1")
        if not (await get("p2")).ok:
            raise error("boom")
        return ["a"]

    with pytest.raises(AssertionError) as caught:
        check(body)
    assert str(caught.value).startswith(
        "request 2 of 2 (GET p2) failed and the expander raised "
        f"{error.__name__}: "
    )
    assert type(caught.value.__cause__) is error


@BOTH
@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_non_exception_is_not_swallowed(
    check: Check, error: type[BaseException]
) -> None:
    async def body(get: Get) -> list[str]:
        if not (await get("p1")).ok:
            raise error
        return ["a"]

    with pytest.raises(error):
        check(body)


@BOTH
@pytest.mark.parametrize("error", [KeyError, PartialExpansionError])
def test_first_expansion_error_propagates(
    check: Check, error: type[Exception]
) -> None:
    raised = error("setup")

    async def body(get: Get) -> list[str]:
        await get("p1")
        raise raised

    with pytest.raises(error) as caught:
        check(body)
    assert caught.value is raised


@BOTH
def test_no_request_fails(check: Check) -> None:
    async def body(get: Get) -> list[str]:
        return ["a"]

    with pytest.raises(AssertionError, match="made no request"):
        check(body)


@BOTH
def test_no_children_fails(check: Check) -> None:
    async def body(get: Get) -> list[str]:
        await get("p1")
        return []

    with pytest.raises(AssertionError) as caught:
        check(body)
    assert str(caught.value) == (
        "the expander returned no children, so there is nothing to test; "
        "choose a ref with children"
    )


@BOTH
@pytest.mark.parametrize("later_error", [None, KeyError("cached")])
def test_request_never_reached_fails(
    check: Check, later_error: Exception | None
) -> None:
    seen: list[str] = []

    async def body(get: Get) -> list[str]:
        if seen:
            if later_error is not None:
                raise later_error
            return ["a"]
        seen.append("p1")
        await get("p1")
        return ["a"]

    with pytest.raises(AssertionError) as caught:
        check(body)
    assert str(caught.value) == (
        "request 1 of 1 (GET p1) was never made: the client or the expander "
        "doesn't behave the same each time"
    )
    assert caught.value.__cause__ is later_error


async def concurrent_pages(get: Get) -> list[str]:
    pages = await asyncio.gather(*(_page(get, url) for url in PAGES))
    return [child for page in pages for child in page]


async def concurrent_pages_skipping(get: Get) -> list[str]:
    results = await asyncio.gather(*(get(url) for url in PAGES))
    return [child for r in results if r.ok for child in _urls(r)]


@pytest.mark.parametrize(
    "check, concurrent",
    [(_check_sync, False), (_check_async, True)],
    ids=["sync", "async"],
)
def test_call_order_may_change(check: Check, concurrent: bool) -> None:
    # The second call is the page in the first expansion, the title in the
    # third one: chosen by number, the page would never fail.
    orders = iter([["title", "p1"], ["title", "p1"], ["p1", "title"]])

    async def body(get: Get) -> list[str]:
        order = next(orders)
        if concurrent:
            results = await asyncio.gather(*(get(url) for url in order))
        else:
            results = [await get(url) for url in order]
        page = results[order.index("p1")]
        return ["a", *(_urls(page) if page.ok else [])]

    with pytest.raises(AssertionError) as caught:
        check(body)
    assert str(caught.value) == (
        "request 2 of 2 (GET p1) failed and the expander lost 2 of 3 children"
    )


@BOTH
@pytest.mark.parametrize("reuse", [False, True], ids=["new", "reused"])
def test_params_make_another_request(check: Check, reuse: bool) -> None:
    async def body(get: Get) -> list[str]:
        children: list[str] = []
        params: dict[str, str] = {}
        for page in "123":
            params = params if reuse else {}
            params["page"] = page
            result = await get("list", params=params)
            if not result.ok and page != "2":
                raise PartialExpansionError(page)
            children += _urls(result) if result.ok else []
        return children

    with pytest.raises(AssertionError) as caught:
        check(body)
    assert str(caught.value) == (
        "request 2 of 3 (GET list params={'page': '2'}) failed "
        "and the expander lost 2 of 6 children"
    )


@BOTH
def test_headers_make_another_request(check: Check) -> None:
    async def body(get: Get) -> list[str]:
        children: list[str] = []
        for first in (0, 50):
            headers = {"Range": f"items={first}-", "Authorization": "secret"}
            result = await get("list", headers=headers)
            if not result.ok and first == 0:
                raise PartialExpansionError("list")
            children += [f"{first}/a"] if result.ok else []
        return children

    with pytest.raises(AssertionError) as caught:
        check(body)
    assert str(caught.value) == (
        "request 2 of 2 (GET list headers=['Range', 'Authorization']) failed "
        "and the expander lost 1 of 2 children"
    )


@BOTH
@pytest.mark.parametrize("name", ["params", "headers", "data", "json"])
def test_read_only_mapping_is_accepted(check: Check, name: str) -> None:
    runs: list[None] = []

    async def body(get: Get) -> list[str]:
        runs.append(None)
        for value in (MappingProxyType({"q": "a"}), {"q": "a"}):
            if not (await get("p1", **{name: value})).ok:
                raise PartialExpansionError("p1")
        return ["a"]

    check(body)
    assert len(runs) == 2  # both are the same request


@BOTH
def test_failure_has_the_default_timeout(check: Check) -> None:
    seen: list[Any] = []

    async def body(get: Get) -> list[str]:
        result = await get("p1")
        if not result.ok:
            seen.append(result.meta["timeout_s"])
            raise PartialExpansionError("p1")
        return ["a"]

    check(body)
    assert seen == [HttpClientConfig().timeout_seconds]


class LazyPages(Sequence[Any]):
    """Requests each page when it is read."""

    def __init__(self, client: Any, on_error: Callable[[], Any]) -> None:
        self.client = client
        self.on_error = on_error

    def __len__(self) -> int:
        return len(PAGES)

    def __getitem__(self, index: Any) -> Any:
        if not self.client.get(PAGES[index]).ok:
            self.on_error()
        return PAGES[index]


def _check_lazy(
    is_async: bool,
    on_error: Callable[[], Any],
    client: FakeClient,
    pages: type[LazyPages] = LazyPages,
) -> None:
    class Lazy:
        def expand(self, ref: object, client: Any) -> Expansion[None, Ref[Any]]:
            return Expansion(None, pages(client, on_error))

    class AsyncLazy:
        async def expand(
            self, ref: object, client: Any
        ) -> Expansion[None, Ref[Any]]:
            # Reading a sequence can't await.
            return Expansion(None, pages(_Now(client), on_error))

    if is_async:
        async_client = AsyncFakeClient()
        async_client.sync = client
        asyncio.run(
            async_assert_atomic_expansion(AsyncLazy(), "ref", async_client)
        )
    else:
        assert_atomic_expansion(Lazy(), "ref", client)


class _Now:
    """Runs the requests of an async fake, which never wait, at once."""

    def __init__(self, client: AsyncHttpClientProtocol) -> None:
        self.client = client

    def get(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        try:
            cast(Any, self.client.get(url, **kwargs)).send(None)
        except StopIteration as stop:
            return stop.value
        raise RuntimeError("the request did not finish")


LAZY = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])


def _raiser(error: BaseException) -> Callable[[], Any]:
    def on_error() -> None:
        raise error

    return on_error


@LAZY
@pytest.mark.parametrize(
    "error",
    [PartialExpansionError("p"), ChildListUnavailableError("p"), OSError("p")],
    ids=["partial", "unavailable", "other"],
)
def test_error_while_reading_children_fails(
    is_async: bool, error: Exception
) -> None:
    with pytest.raises(AssertionError) as caught:
        _check_lazy(is_async, _raiser(error), FakeClient())
    assert str(caught.value) == (
        "request 1 of 3 (GET p1) failed and reading child_refs raised "
        f"{type(error).__name__}: p; expand() must raise it"
    )
    assert caught.value.__cause__ is error


@LAZY
def test_non_exception_while_reading_children(is_async: bool) -> None:
    with pytest.raises(KeyboardInterrupt):
        _check_lazy(is_async, _raiser(KeyboardInterrupt()), FakeClient())


class FailingClient(FakeClient):
    def get(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return Err(TransientNetworkError(url))


@LAZY
def test_first_error_while_reading_children_propagates(
    is_async: bool,
) -> None:
    error = PartialExpansionError("p1")
    with pytest.raises(PartialExpansionError) as caught:
        _check_lazy(is_async, _raiser(error), FailingClient())
    assert caught.value is error


@LAZY
@pytest.mark.parametrize("first", [False, True], ids=["later", "first"])
def test_value_refused_while_reading_children(
    is_async: bool, first: bool
) -> None:
    class Refused(LazyPages):
        def __getitem__(self, index: Any) -> Any:
            if first or not self.client.get(PAGES[index]).ok:
                try:
                    self.client.get("form", data=_lines())
                except TypeError as error:
                    raise PartialExpansionError("form") from error
            return PAGES[index]

    with pytest.raises(TypeError, match="data of GET form"):
        _check_lazy(is_async, _raiser(OSError()), FakeClient(), Refused)


@BOTH
def test_equal_requests_are_one(check: Check) -> None:
    runs: list[None] = []

    async def body(get: Get) -> list[str]:
        runs.append(None)
        for timeout in (1.0, 2.0):
            result = await get("p1", params=None, timeout=timeout)
            if not result.ok and timeout == 2.0:
                raise ChildListUnavailableError("p1")
        return await _page(get, "p1") + await _page(get, "p2")

    check(body)
    assert len(runs) == 3  # the full one, then p1 and p2


def test_message_shows_the_body_shortened() -> None:
    class Posts:
        def expand(
            self, ref: object, client: SyncHttpClientProtocol
        ) -> Expansion[None, Ref[Any]]:
            form = client.post("form", data="x" * 500)
            client.post("api", json={"q": 1}, headers={"a": "b"})
            return _expansion(["a", "b"] if form.ok else ["b"])

    with pytest.raises(AssertionError) as caught:
        assert_atomic_expansion(Posts(), "ref", FakeClient())
    message = str(caught.value)
    assert message.startswith("request 1 of 2 (POST form data='xxx")
    assert message.endswith(
        "xxx') failed and the expander lost 1 of 2 children"
    )
    assert len(message) < 120


def _lines() -> Any:
    return (line for line in ["a"])


@BOTH
@pytest.mark.parametrize("hide", ["no", "swallow", "wrap"])
@pytest.mark.parametrize(
    "name, make",
    [
        ("data", _lines),
        ("data", lambda: BytesIO(b"a")),
        ("json", lambda: {"q": _lines()}),
        ("params", lambda: {"q": BytesIO(b"a")}),
        ("headers", lambda: {"q": BytesIO(b"a")}),
        ("json", lambda: MappingProxyType({"q": _lines()})),
    ],
    ids=[
        "generator",
        "BytesIO",
        "dict-generator",
        "dict-BytesIO",
        "headers",
        "read-only-generator",
    ],
)
def test_value_without_equal_copy_is_refused(
    check: Check, name: str, make: Callable[[], Any], hide: str
) -> None:
    sent: list[None] = []

    async def body(get: Get) -> list[str]:
        try:
            await get("form", **{name: make()})
            sent.append(None)
        except Exception as error:
            if hide == "no":
                raise
            if hide == "wrap":
                raise PartialExpansionError("form") from error
        return await _page(get, "p1")

    with pytest.raises(TypeError) as caught:
        check(body)
    assert str(caught.value) == (
        f"can't recognise {name} of GET form in the next expansion: "
        "use a value that compares equal, such as a dict or bytes"
    )
    assert sent == []


@BOTH
@pytest.mark.parametrize("wrap", [False, True], ids=["swallow", "wrap"])
def test_value_refused_in_a_later_expansion(check: Check, wrap: bool) -> None:
    async def body(get: Get) -> list[str]:
        result = await get("p1")
        if not result.ok:
            try:
                await get("form", data=_lines())
            except Exception as error:
                if wrap:
                    raise PartialExpansionError("form") from error
        return ["a"]

    with pytest.raises(TypeError, match="data of GET form"):
        check(body)


@BOTH
@pytest.mark.parametrize(
    "kwargs", [{"data": b"a"}, {"data": {"q": "a"}}, {"json": {"q": [1]}}]
)
def test_value_with_equal_copy_passes(
    check: Check, kwargs: dict[str, Any]
) -> None:
    async def body(get: Get) -> list[str]:
        if not (await get("form", **kwargs)).ok:
            raise ChildListUnavailableError("form")
        return ["a"]

    check(body)


@BOTH
@pytest.mark.parametrize(
    "name, requests",
    [("params", 1), ("headers", 1), ("data", 2), ("json", 2)],
)
def test_empty_value(check: Check, name: str, requests: int) -> None:
    runs: list[None] = []

    async def body(get: Get) -> list[str]:
        runs.append(None)
        for kwargs in ({}, {name: {}}):
            if not (await get("p1", **kwargs)).ok:
                raise PartialExpansionError("p1")
        return ["a"]

    check(body)
    assert len(runs) == 1 + requests


def test_concurrent_requests() -> None:
    _check_async(concurrent_pages)
    with pytest.raises(AssertionError, match=r"request 1 of 3 \(GET p1\)"):
        _check_async(concurrent_pages_skipping)


@pytest.mark.parametrize(
    "check, passes", [(_check_sync, False), (_check_async, True)]
)
def test_order_matters_only_when_sync(check: Check, passes: bool) -> None:
    runs: list[None] = []

    async def body(get: Get) -> list[str]:
        await get("p1")
        runs.append(None)
        return ["a", "b", "a"] if len(runs) == 1 else ["a", "a", "b"]

    if passes:
        check(body)
    else:
        with pytest.raises(AssertionError, match="in another order"):
            check(body)


@pytest.mark.parametrize("children", [["a", "a", "a"], ["a", "b", "b"]])
def test_any_order_counts_duplicates(children: list[str]) -> None:
    async def body(get: Get) -> list[str]:
        return ["a", "a", "b"] if (await get("p1")).ok else children

    with pytest.raises(AssertionError, match="lost 1 of 3 children"):
        _check_async(body)


@BOTH
def test_more_children_fail(check: Check) -> None:
    async def body(get: Get) -> list[str]:
        return ["a", "b"] if (await get("p1")).ok else ["a", "b", "b"]

    with pytest.raises(AssertionError) as caught:
        check(body)
    assert str(caught.value) == (
        "request 1 of 1 (GET p1) failed and the expander returned "
        "3 children instead of 2"
    )


def test_unhashable_refs() -> None:
    def refs(*ids: int) -> list[Ref[Any]]:
        return [Ref("same", {"id": number}) for number in ids]

    async def reorders(get: Get) -> list[Ref[Any]]:
        return refs(1, 2, 2) if (await get("p1")).ok else refs(2, 1, 2)

    async def duplicates(get: Get) -> list[Ref[Any]]:
        return refs(1, 2, 2) if (await get("p1")).ok else refs(1, 1, 2)

    _check_async(reorders)
    with pytest.raises(AssertionError, match="lost 1 of 3 children"):
        _check_async(duplicates)


KWARGS: dict[str, dict[str, Any]] = {
    "get": {"params": {"page": "2"}, "timeout": 3.0},
    "head": {"allow_redirects": False},
    "post": {"json": {"q": 1}, "idempotent": True},
    "download": {"headers": {"a": "b"}, "context": {"job": "j"}},
}


class AllMethods:
    """Calls every client method and keeps what the failed one returned."""

    def __init__(self) -> None:
        self.failed: list[Result[Any, Exception]] = []

    def _keep(self, result: Result[Any, Exception]) -> None:
        if not result.ok:
            self.failed.append(result)
            raise PartialExpansionError("failed")

    def expand(
        self, ref: object, client: SyncHttpClientProtocol
    ) -> Expansion[None, Ref[Any]]:
        assert isinstance(client, SyncHttpClientProtocol)
        with client as entered:
            assert entered is client
            for method, kwargs in KWARGS.items():
                self._keep(getattr(entered, method)(method, **kwargs))
        client.close()
        return _expansion(["a"])


class AsyncAllMethods(AllMethods):
    async def expand(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, ref: object, client: AsyncHttpClientProtocol
    ) -> Expansion[None, Ref[Any]]:
        assert isinstance(client, AsyncHttpClientProtocol)
        async with client as entered:
            assert entered is client
            for method, kwargs in KWARGS.items():
                self._keep(await getattr(entered, method)(method, **kwargs))
        await client.aclose()
        return _expansion(["a"])


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_client_is_passed_through(is_async: bool) -> None:
    if is_async:
        expander = AsyncAllMethods()
        async_client = AsyncFakeClient()
        asyncio.run(
            async_assert_atomic_expansion(expander, "ref", async_client)
        )
        client = async_client.sync
    else:
        expander = AllMethods()
        client = FakeClient()
        assert_atomic_expansion(expander, "ref", client)

    every = [(method, method, kwargs) for method, kwargs in KWARGS.items()]
    # The full expansion, then one for each request, cut at the failed one.
    assert client.calls == every + [c for n in range(4) for c in every[:n]]
    assert client.events[:3] == ["enter", "exit", "close"]
    assert [type(r.error) for r in expander.failed] == [
        TransientNetworkError
    ] * 4
    get, head, post, download = (r.meta for r in expander.failed)
    assert get == {
        "method": "GET",
        "url": "get",
        "attempts": 1,
        "timeout_s": 3.0,
        "final_error": "ConnectionError",
    }
    assert (head["method"], post["method"]) == ("HEAD", "POST")
    assert download["method"] == "GET"
    assert download["context"] == {"job": "j"}
    assert download["job"] == "j"


class OtherWhenEntered(FakeClient):
    """Its requests work only on the object that ``__enter__`` returns."""

    def __init__(self) -> None:
        super().__init__()
        self.inner = FakeClient()

    def __enter__(self) -> FakeClient:
        super().__enter__()
        return self.inner


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_entered_client_is_used(is_async: bool) -> None:
    outer = OtherWhenEntered()
    if is_async:

        class AsyncOther(AsyncFakeClient):
            async def __aenter__(self) -> AsyncFakeClient:
                entered = AsyncFakeClient()
                entered.sync = outer.__enter__()
                return entered

        client = AsyncOther()
        client.sync = outer
        asyncio.run(
            async_assert_atomic_expansion(
                AsyncAllMethods(), "ref", cast(Any, client)
            )
        )
    else:
        assert_atomic_expansion(AllMethods(), "ref", cast(Any, outer))
    assert outer.calls == []
    assert len(outer.inner.calls) == 10  # 4 + 0 + 1 + 2 + 3
    assert outer.events[:3] == ["enter", "exit", "close"]
    assert outer.inner.events == []


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_only_protocol_methods(is_async: bool) -> None:
    class Extra:
        def expand(self, ref: object, client: Any) -> Any:
            return client.get_page("p1")

    with pytest.raises(AttributeError, match="get_page"):
        if is_async:
            asyncio.run(
                async_assert_atomic_expansion(Extra(), "ref", AsyncFakeClient())
            )
        else:
            assert_atomic_expansion(Extra(), "ref", FakeClient())


@pytest.mark.parametrize(
    "module, absent", [("ladon", "ladon.testing"), ("ladon.testing", "pytest")]
)
def test_import_stays_light(module: str, absent: str) -> None:
    code = f"import sys, {module}; sys.exit({absent!r} in sys.modules)"
    subprocess.run([sys.executable, "-c", code], check=True)
