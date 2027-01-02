"""Helpers to test adapters.

An expander returns every child or raises. One that loses a page of a listing
and returns the rest looks like a complete, smaller result: the missing
children are never retried and never counted. These helpers find that::

    assert_atomic_expansion(expander, ref, client)
    await async_assert_atomic_expansion(expander, ref, client)

``client`` must work, and give the same answers each time; a fake with fixed
answers is the usual choice. ``ref`` must have children. The helper expands it
once to get the full child list and the distinct requests: method, URL,
``params``, ``headers``, ``data`` and ``json``. Then it expands once for each
of them, and makes every call of that request, retries included, return an
``Err`` with a ``TransientNetworkError``.
Each time the expander must raise ``PartialExpansionError`` or
``ChildListUnavailableError``, or return the full child list, as it may when
the request was an optional one. Otherwise the helper raises
``AssertionError``.

A value of ``params``, ``headers``, ``data`` or ``json`` that has no equal
copy, such as an open file or a generator, can't be recognised again and raises
``TypeError``. A header that differs each time, such as a request ID, fails the
check, because the request is never made again.

The expander gets a client with only the methods of the client protocol;
anything else raises ``AttributeError``. It must not keep answers between
expansions: a cache filled by the first one hides lost children. Test an
expander that has a cache with a fake of your own.

A page that answers successfully but is cut short is not covered: only the
adapter knows how many children to expect.
"""

from __future__ import annotations

import reprlib
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any, Self, TypeVar, cast

from .networking.config import HttpClientConfig
from .networking.errors import HttpClientError, TransientNetworkError
from .networking.protocols import (
    AsyncHttpClientProtocol,
    SyncHttpClientProtocol,
)
from .networking.types import Err, Result
from .plugins.async_protocol import AsyncExpander
from .plugins.errors import ChildListUnavailableError, PartialExpansionError
from .plugins.protocol import Expander, Expansion

__all__ = ["assert_atomic_expansion", "async_assert_atomic_expansion"]

RefT = TypeVar("RefT")

# Method, URL and the arguments in _CONTENT. May be unhashable.
_Request = tuple[str, str, dict[str, Any]]
_CONTENT = ("params", "headers", "data", "json")


def assert_atomic_expansion(
    expander: Expander[RefT, Any, Any],
    ref: RefT,
    client: SyncHttpClientProtocol,
) -> None:
    """Check that no failed request makes *expander* lose children.

    The children must come back in the same order each time.

    Args:
        expander: The expander to test.
        ref: A ref it can expand with *client*.
        client: A client whose requests succeed.

    Raises:
        AssertionError: A failed request led to other children or to another
            exception, or to any exception while ``child_refs`` was read; the
            first expansion made no request or returned no children; or a
            later one didn't make the request chosen to fail.
        TypeError: A request has a ``params``, ``headers``, ``data`` or
            ``json`` value without an equal copy, such as a generator.
        Exception: Whatever the first expansion, with no failure, raises.
    """
    first = _Client(client)
    try:
        full = list(expander.expand(ref, first).child_refs)
    except Exception:
        first.raise_refused()
        raise
    requests = _check_first(first, full)
    for request in requests:
        broken = _Client(client, failing=request)
        try:
            expansion = expander.expand(ref, broken)
        except Exception as error:
            _check_error(broken, requests, error)
        else:
            children = _read_children(broken, requests, expansion)
            _check_children(broken, requests, full, children, any_order=False)


async def async_assert_atomic_expansion(
    expander: AsyncExpander[RefT, Any, Any],
    ref: RefT,
    client: AsyncHttpClientProtocol,
) -> None:
    """Async version of :func:`assert_atomic_expansion`.

    Requests may be concurrent, and the children may come back in another
    order.
    """
    first = _AsyncClient(client)
    try:
        full = list((await expander.expand(ref, first)).child_refs)
    except Exception:
        first.raise_refused()
        raise
    requests = _check_first(first, full)
    for request in requests:
        broken = _AsyncClient(client, failing=request)
        try:
            expansion = await expander.expand(ref, broken)
        except Exception as error:
            _check_error(broken, requests, error)
        else:
            children = _read_children(broken, requests, expansion)
            _check_children(broken, requests, full, children, any_order=True)


class _Recorder:
    """Keeps the distinct requests of one expansion and fails one of them."""

    def __init__(self, client: Any, failing: _Request | None = None) -> None:
        self._client = client
        self._entered = client
        self.failing = failing
        self.made: list[_Request] = []
        self._refused: TypeError | None = None

    def raise_refused(self) -> None:
        """Raise the ``TypeError`` of a request, if the expander hid it."""
        if self._refused is not None:
            raise self._refused from None

    def _failure(
        self, method: str, url: str, kwargs: dict[str, Any]
    ) -> Result[Any, HttpClientError] | None:
        content: dict[str, Any] = {}
        for name in _CONTENT:
            value = kwargs.get(name)
            if value is None:
                continue
            # An expander may reuse one dict and change it between requests.
            copy = _equal_copy(value)
            if copy is None:
                self._refused = TypeError(
                    f"can't recognise {name} of {method.upper()} {url} in the "
                    "next expansion: use a value that compares equal, such as "
                    "a dict or bytes"
                )
                raise self._refused
            content[name] = copy
        for name in ("params", "headers"):
            if not content.get(name):
                content.pop(name, None)  # empty ones are not sent
        request = (method, url, content)
        if request not in self.made:
            self.made.append(request)
        if request != self.failing:
            return None
        # The keys that the real clients set when there is no response.
        context = dict(kwargs.get("context") or {})
        timeout = kwargs.get("timeout")
        if timeout is None:
            timeout = HttpClientConfig().timeout_seconds
        meta: dict[str, Any] = {
            "method": "GET" if method == "download" else method.upper(),
            "url": url,
            "attempts": 1,
            "timeout_s": timeout,
            "final_error": "ConnectionError",
        }
        if context:
            meta = {**context, **meta, "context": context}
        return Err(TransientNetworkError("failed by ladon.testing"), meta)


class _Client(_Recorder):
    def get(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self._request("get", url, kwargs)

    def head(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self._request("head", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self._request("post", url, kwargs)

    def download(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return self._request("download", url, kwargs)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        self._entered = self._client.__enter__()
        return self

    def __exit__(self, *args: object) -> None:
        self._client.__exit__(*args)

    def _request(
        self, method: str, url: str, kwargs: dict[str, Any]
    ) -> Result[Any, Exception]:
        return self._failure(method, url, kwargs) or getattr(
            self._entered, method
        )(url, **kwargs)


class _AsyncClient(_Recorder):
    async def get(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return await self._request("get", url, kwargs)

    async def head(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return await self._request("head", url, kwargs)

    async def post(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return await self._request("post", url, kwargs)

    async def download(self, url: str, **kwargs: Any) -> Result[Any, Exception]:
        return await self._request("download", url, kwargs)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        self._entered = await self._client.__aenter__()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self._client.__aexit__(*args)

    async def _request(
        self, method: str, url: str, kwargs: dict[str, Any]
    ) -> Result[Any, Exception]:
        return self._failure(method, url, kwargs) or await getattr(
            self._entered, method
        )(url, **kwargs)


def _equal_copy(value: Any) -> Any:
    """Return a copy, or ``None`` if there is none that equals *value*."""
    try:
        known = cast(object, value)  # keeps value an Any for pyright
        if isinstance(known, Mapping) and not isinstance(known, dict):
            value = dict(value)
        copy = deepcopy(value)
        return copy if copy == value else None
    except Exception:  # such as an open file
        return None


def _check_first(first: _Recorder, full: Sequence[object]) -> list[_Request]:
    first.raise_refused()
    if not first.made:
        raise AssertionError(
            "the expander made no request with the client, "
            "so there is nothing to test"
        )
    if not full:
        raise AssertionError(
            "the expander returned no children, so there is nothing to test; "
            "choose a ref with children"
        )
    return first.made


def _failed_request(
    broken: _Recorder,
    requests: list[_Request],
    error: Exception | None = None,
) -> str:
    broken.raise_refused()
    request = cast(_Request, broken.failing)
    method, url, content = request
    if "headers" in content:  # only the names: values may hold credentials
        content = {**content, "headers": list(dict(content["headers"]))}
    shown = [f"{key}={reprlib.repr(value)}" for key, value in content.items()]
    name = (
        f"request {requests.index(request) + 1} of {len(requests)} "
        f"({' '.join([method.upper(), url, *shown])})"
    )
    if request not in broken.made:
        raise AssertionError(
            f"{name} was never made: the client "
            "or the expander doesn't behave the same each time"
        ) from error
    return f"{name} failed"


def _check_error(
    broken: _Recorder, requests: list[_Request], error: Exception
) -> None:
    failed = _failed_request(broken, requests, error)
    if not isinstance(
        error, (PartialExpansionError, ChildListUnavailableError)
    ):
        raise AssertionError(
            f"{failed} and the expander raised {type(error).__name__}: {error}"
        ) from error


def _read_children(
    broken: _Recorder,
    requests: list[_Request],
    expansion: Expansion[Any, Any],
) -> list[Any]:
    """Read ``child_refs``, which may be lazy and make requests."""
    try:
        return list(expansion.child_refs)
    except Exception as error:
        # The runner reads them where it can't skip only this branch.
        failed = _failed_request(broken, requests, error)
        raise AssertionError(
            f"{failed} and reading child_refs raised "
            f"{type(error).__name__}: {error}; expand() must raise it"
        ) from error


def _check_children(
    broken: _Recorder,
    requests: list[_Request],
    full: Sequence[object],
    children: Sequence[object],
    *,
    any_order: bool,
) -> None:
    failed = _failed_request(broken, requests)
    lost = _count_lost(full, children)
    if lost:
        problem = f"lost {lost} of {len(full)} children"
    elif len(children) != len(full):
        problem = f"returned {len(children)} children instead of {len(full)}"
    elif not any_order and children != full:
        problem = "returned the children in another order"
    else:
        return
    raise AssertionError(f"{failed} and the expander {problem}")


def _count_lost(full: Sequence[object], children: Sequence[object]) -> int:
    # Refs may be unhashable, so no sets or Counter.
    rest = list(children)
    lost = 0
    for item in full:
        if item in rest:
            rest.remove(item)
        else:
            lost += 1
    return lost
