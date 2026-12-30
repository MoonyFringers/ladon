"""Run telemetry: who a run is, and what failed in it.

See ADR-017. This module imports nothing from the runners or plugins, so
either side can depend on it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterator, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, cast

__all__ = [
    "CrawlFailure",
    "EmptyDiscovery",
    "InputDataError",
    "RunContext",
    "RunIdentity",
    "RunSnapshot",
    "RunStatus",
    "current_run",
]


class _Labels(Mapping[str, str]):
    """Read-only copy of a label mapping.

    ``types.MappingProxyType`` can be neither pickled nor deep-copied, which
    would break ``dataclasses.asdict()`` and copying an identity.
    """

    def __init__(self, labels: Mapping[str, str]) -> None:
        self._data = dict(labels)

    def __getitem__(self, key: str) -> str:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return repr(self._data)


@dataclass(frozen=True)
class RunContext:
    """Caller-supplied description of a run, passed as ``context=``.

    ``run_id`` identifies the run; supply a distinct one for each fresh run,
    or leave it ``None`` to have a UUIDv4 string generated.
    ``parent_run_id`` links related runs and ``attempt`` counts from 1.
    ``labels`` are copied into a read-only mapping and treated as opaque.

    Raises:
        ValueError: ``run_id`` is empty, or ``attempt`` is below 1.
        TypeError:  ``attempt`` is not an ``int``, or is a ``bool``.
    """

    run_id: str | None = None
    parent_run_id: str | None = None
    attempt: int = 1
    labels: Mapping[str, str] = field(
        default_factory=dict[str, str], hash=False
    )

    def __post_init__(self) -> None:
        # resolve_multi() reads an empty ID as "none given", so accepting one
        # here would silently record decisions under another ID.
        if self.run_id == "":
            raise ValueError("run_id must not be empty; use None to generate")
        attempt = cast(object, self.attempt)
        if isinstance(attempt, bool) or not isinstance(attempt, int):
            raise TypeError(
                f"attempt must be an int, got {type(attempt).__name__}"
            )
        if attempt < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt}")
        object.__setattr__(self, "labels", _Labels(self.labels))


@dataclass(frozen=True)
class RunIdentity:
    """Resolved identity of a run, as returned by :func:`current_run`.

    Mirrors :class:`RunContext`, except that ``run_id`` is always set.
    ``run_id_generated`` tells whether Ladon generated it.
    """

    run_id: str
    parent_run_id: str | None
    attempt: int
    labels: Mapping[str, str] = field(hash=False)
    run_id_generated: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _Labels(self.labels))


@dataclass(frozen=True)
class BoundRun:
    """Internal: a context together with the identity made from it."""

    context: RunContext
    identity: RunIdentity


_current_run: ContextVar[RunIdentity | None] = ContextVar(
    "ladon_current_run", default=None
)


def current_run() -> RunIdentity | None:
    """Return the identity of the run this code is part of, or ``None``.

    Asyncio tasks and ``asyncio.to_thread()`` carry the value over. Work
    submitted to a thread pool does not do so reliably, so submit it under a
    copy of the context: ``pool.submit(contextvars.copy_context().run, work)``.
    """
    return _current_run.get()


def make_identity(context: RunContext | None) -> RunIdentity:
    """Internal: resolve a context, generating a run ID if it has none."""
    if context is None:
        context = RunContext()
    return RunIdentity(
        run_id=(
            str(uuid.uuid4()) if context.run_id is None else context.run_id
        ),
        parent_run_id=context.parent_run_id,
        attempt=context.attempt,
        labels=context.labels,
        run_id_generated=context.run_id is None,
    )


# Not @contextmanager: it assigns exc.__traceback__ on the way out, which turns
# a frozen-dataclass exception from the adapter into FrozenInstanceError.
class _Binding:
    def __init__(self, identity: RunIdentity) -> None:
        self._identity = identity

    def __enter__(self) -> None:
        self._token: Token[RunIdentity | None] = _current_run.set(
            self._identity
        )

    def __exit__(self, *exc_info: object) -> None:
        _current_run.reset(self._token)


def bind_run(identity: RunIdentity) -> _Binding:
    """Internal: make ``identity`` the current run inside the block."""
    return _Binding(identity)


class _RunIdFilter(logging.Filter):
    """Adds ``run_id`` to every record and never drops one."""

    def filter(self, record: logging.LogRecord) -> bool:
        identity = current_run()
        if identity is None:
            record.__dict__.setdefault("run_id", None)
        else:
            # Overwrite: an application's LogRecordFactory may preset
            # run_id=None for a shared formatter.
            record.__dict__["run_id"] = identity.run_id
        return True


# Internal: shared, because a logger ignores a filter it already has.
run_id_filter = _RunIdFilter()


class InputDataError(Exception):
    """The source's data is at fault, not the crawler or its plugin.

    Raise it from ``Sink.consume()`` or a callback when the site served
    something that cannot become a record, such as a withdrawn page or a
    missing mandatory field. The resulting :class:`CrawlFailure` has
    ``reason_category="input_data"``. From an expander it is fatal, like any
    exception that is not one of the two child-list errors.

    ``retryable`` says whether a later run may succeed. Left at ``None`` it is
    decided by the cause, so ``raise InputDataError(...) from result.error``
    keeps the retryability of the HTTP error.
    """

    retryable: bool | None = None

    def __init__(self, *args: object, retryable: bool | None = None) -> None:
        super().__init__(*args)
        # Only when given: None would hide a subclass's class attribute.
        if retryable is not None:
            self.retryable = retryable


@dataclass(frozen=True)
class CrawlFailure:
    """One failure of a run, as found in ``RunResult.failures``.

    Attributes:
        stage: Where it happened.
        ref: The ref being processed, or ``None`` when unavailable.
        parent_ref: The ref that produced ``ref``, or ``None`` when
            unavailable. Always ``None`` for leaves of an executed plan.
        exc_type: Class name of the exception.
        message: Text of the exception.
        reason_category: ``"input_data"`` for an :class:`InputDataError`,
            otherwise ``"crawler_structural"``. Causes do not count.
        retryable: Whether a later run may succeed: the first ``bool``
            attribute of that name on the exception or along its
            ``__cause__`` chain, otherwise ``False``.
        ts: When the failure was caught, in UTC. Ignored by ``==`` and
            ``hash()``.
        branch_isolated: ``True`` exactly for an expansion failure that
            skipped one branch of the tree.
    """

    stage: Literal["discover", "expand", "consume", "callback"]
    # Refs are usually unhashable, which must not make a result unhashable.
    ref: object | None = field(hash=False)
    parent_ref: object | None = field(hash=False)
    exc_type: str
    message: str
    reason_category: Literal["input_data", "crawler_structural"]
    retryable: bool
    # Not compared: runs with the same outcome must compare equal.
    ts: datetime = field(compare=False)
    branch_isolated: bool = False


@dataclass(frozen=True)
class EmptyDiscovery:
    """Returned by ``discover()`` when there is intentionally nothing to crawl.

    Without it, discovering zero refs is reported as
    :attr:`RunStatus.DISCOVERY_EMPTY`. ``reason`` says why there is nothing.
    """

    reason: str


class RunStatus(StrEnum):
    """How a run ended.

    ``CANCELLED`` and ``NOT_READY`` are not reported by any runner yet.
    """

    DONE = "done"
    FAILED = "failed"
    PARTIAL = "partial"
    DISCOVERY_FAILED = "discovery_failed"
    DISCOVERY_EMPTY = "discovery_empty"
    CANCELLED = "cancelled"
    NOT_READY = "not_ready"


@dataclass(frozen=True, kw_only=True)
class RunSnapshot:
    """Terminal record of a run, as found in ``PluginRunResult.run_record``.

    The refs in ``failures`` and ``top_ref`` are the adapter's own objects, not
    copies.

    Attributes:
        run_id, run_id_generated, parent_run_id, attempt, labels: As in
            :class:`RunIdentity`.
        plugin_name: The plugin's ``name``.
        adapter_version: The plugin's optional ``version`` attribute.
        ladon_version: Version of Ladon.
        top_ref: The single root ref; ``None`` for a plugin run.
        started_at: When the run started, in UTC.
        discovered: Refs yielded by discovery, including any discarded
            because discovery failed afterwards.
        roots_started: Roots that were run.
        failures: The discovery failure, or each root's failures in root
            order.
        status: How the run ended.
        finished_at: When the run finished, in UTC.
    """

    run_id: str
    run_id_generated: bool
    parent_run_id: str | None
    attempt: int
    labels: Mapping[str, str] = field(hash=False)
    plugin_name: str
    adapter_version: str | None
    ladon_version: str
    top_ref: object | None = field(hash=False)
    started_at: datetime
    discovered: int
    roots_started: int
    failures: tuple[CrawlFailure, ...]
    status: RunStatus
    finished_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _Labels(self.labels))


def _is_retryable(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        # A property on an adapter's exception may raise anything, and one bad
        # leaf must not stop the run. A synchronous property cannot receive a
        # real cancellation of the run, so CancelledError is its own.
        try:
            value: object = getattr(current, "retryable", None)
        except (Exception, asyncio.CancelledError):
            value = None
        if isinstance(value, bool):
            return value
        current = current.__cause__
    return False


def make_failure(
    stage: Literal["discover", "expand", "consume", "callback"],
    exc: BaseException,
    *,
    ref: object | None,
    parent_ref: object | None,
    branch_isolated: bool = False,
) -> CrawlFailure:
    """Internal: describe ``exc``, which was caught just now."""
    # First: str() and the retryable lookup run adapter code, which may be slow.
    ts = datetime.now(UTC)
    return CrawlFailure(
        stage=stage,
        ref=ref,
        parent_ref=parent_ref,
        exc_type=type(exc).__name__,
        message=str(exc),
        reason_category=(
            "input_data"
            if isinstance(exc, InputDataError)
            else "crawler_structural"
        ),
        retryable=_is_retryable(exc),
        ts=ts,
        branch_isolated=branch_isolated,
    )
