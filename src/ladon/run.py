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
from typing import Generic, Literal, cast

from typing_extensions import TypeVar

__all__ = [
    "CrawlFailure",
    "EmptyDiscovery",
    "InputDataError",
    "LeafContext",
    "LeafOutcome",
    "LeafRejected",
    "PlanAlreadyExecutedError",
    "Quarantined",
    "RootCounts",
    "RootOutcome",
    "RootStatus",
    "RunContext",
    "RunIdentity",
    "RunSnapshot",
    "RunStatus",
    "current_leaf",
    "current_run",
    "exit_code_for",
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


@dataclass(frozen=True, kw_only=True)
class LeafContext:
    """The leaf being processed, as returned by :func:`current_leaf`.

    ``(root_index, leaf_index)`` identifies a leaf only within one attempt of
    one run. To match stored data to a leaf, use it together with
    ``run.run_id``, and with ``run.attempt`` when several attempts share a
    ``run_id``. Never use ``ref``, because refs may repeat.

    Attributes:
        run: Identity of the run.
        ref: The leaf ref passed to the sink.
        parent_ref: The ref that produced ``ref``: the top ref for first-level
            children, ``None`` for leaves of an executed plan.
        root_index: Position of the root in discovery order, from 0. It is 0
            for a single-root crawl and for plan execution.
        leaf_index: Position among the root's leaves left after all filters
            and limits, from 0. It is the ``N`` of ``ref[N]`` in ``errors``.
        consume_ms: Duration of the consume, ``None`` while the leaf runs.
        callback_ms: Duration of the callback, ``None`` while the leaf runs.
    """

    run: RunIdentity
    # Refs are usually unhashable, which must not make a context unhashable.
    ref: object = field(hash=False)
    parent_ref: object | None = field(hash=False)
    root_index: int
    leaf_index: int
    consume_ms: float | None = None
    callback_ms: float | None = None


# One variable for both, so that run and leaf can never disagree.
_current: ContextVar[tuple[RunIdentity | None, LeafContext | None]] = (
    ContextVar("ladon_current", default=(None, None))
)


def current_run() -> RunIdentity | None:
    """Return the identity of the run this code is part of, or ``None``.

    Asyncio tasks and ``asyncio.to_thread()`` carry the value over. Work
    submitted to a thread pool does not do so reliably, so submit it under a
    copy of the context: ``pool.submit(contextvars.copy_context().run, work)``.
    """
    return _current.get()[0]


def current_leaf() -> LeafContext | None:
    """Return the leaf this code is working on, or ``None``.

    It is set while the sink consumes a leaf and while the callback handles its
    record, and both see the same object. It is ``None`` in discovery,
    expanders and ``on_progress``, and outside a run. A run started from a
    sink or callback does not see the outer leaf, but planning without a
    context is not a run, so the outer leaf stays visible there. When the value
    is not ``None``, its ``run`` is :func:`current_run`.

    Asyncio tasks and ``asyncio.to_thread()`` carry the value over. Work
    submitted to a thread pool does not do so reliably, so submit it under a
    copy of the context: ``pool.submit(contextvars.copy_context().run, work)``.
    A task that outlives the callback keeps the old value.
    """
    return _current.get()[1]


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
    def __init__(self, run: RunIdentity, leaf: LeafContext | None) -> None:
        self._value = (run, leaf)

    def __enter__(self) -> None:
        self._token: Token[tuple[RunIdentity | None, LeafContext | None]] = (
            _current.set(self._value)
        )

    def __exit__(self, *exc_info: object) -> None:
        _current.reset(self._token)


def bind_run(identity: RunIdentity) -> _Binding:
    """Internal: make ``identity`` the current run inside the block."""
    # No leaf: a run started inside a leaf must not pass it on as its own.
    return _Binding(identity, None)


def bind_leaf(leaf: LeafContext) -> _Binding:
    """Internal: make ``leaf`` the current leaf inside the block."""
    return _Binding(leaf.run, leaf)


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


class PlanAlreadyExecutedError(ValueError):
    """A plan made with a context was executed or closed before.

    Such a plan is one run, and a run can end only once. Plans derived from it
    by filtering or copying belong to the same run. Nothing was executed by the
    call that raised this.
    """


class LeafRejected(Exception):
    """Raised by ``Sink.consume()`` for a leaf that is not wanted.

    Examples are a duplicate or an item outside the crawl's scope. The leaf
    counts as ``rejected``, which is neither a success nor a failure: no
    callback runs and there is no :class:`CrawlFailure`. ``reason`` is logged.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


QuarantinedRecordT_co = TypeVar(
    "QuarantinedRecordT_co", covariant=True, default=object
)


@dataclass(frozen=True)
class Quarantined(Generic[QuarantinedRecordT_co]):
    """Returned by ``Sink.consume()`` with a record that needs a check first.

    The leaf counts as ``quarantined``, which is a successful consume, but the
    callback does not run. The runner does not keep ``record``: a sink that
    needs it later must store it before returning.
    """

    record: QuarantinedRecordT_co = field(hash=False)
    reason: str


LeafOutcome = Literal[
    "committed",
    "failed",
    "callback_failed",
    "rejected",
    "quarantined",
    "deferred",
    "skipped",
]
"""How a selected leaf ended. Every leaf has exactly one outcome."""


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
    """How a run ended."""

    DONE = "done"
    FAILED = "failed"
    PARTIAL = "partial"
    DISCOVERY_FAILED = "discovery_failed"
    DISCOVERY_EMPTY = "discovery_empty"
    CANCELLED = "cancelled"
    NOT_READY = "not_ready"


_EXIT_CODES: dict[RunStatus, int] = {
    RunStatus.DONE: 0,
    RunStatus.FAILED: 1,
    RunStatus.PARTIAL: 2,
    RunStatus.DISCOVERY_FAILED: 3,
    RunStatus.DISCOVERY_EMPTY: 3,
    RunStatus.CANCELLED: 4,
    RunStatus.NOT_READY: 75,
}


def exit_code_for(status: RunStatus) -> int:
    """Return the exit code for a terminal status.

    ``done``: 0; ``failed``: 1; ``partial``: 2;
    ``discovery_failed`` and ``discovery_empty``: 3; ``cancelled``: 4;
    ``not_ready``: 75 (EX_TEMPFAIL).
    """
    return _EXIT_CODES[status]


class RootStatus(StrEnum):
    """How one root ended: a :class:`RunStatus` value, or ``SKIPPED``.

    ``SKIPPED`` is a root that was discovered but never started.
    """

    DONE = "done"
    FAILED = "failed"
    PARTIAL = "partial"
    DISCOVERY_FAILED = "discovery_failed"
    DISCOVERY_EMPTY = "discovery_empty"
    CANCELLED = "cancelled"
    NOT_READY = "not_ready"
    SKIPPED = "skipped"


@dataclass(frozen=True, kw_only=True)
class RootCounts:
    """Leaf accounting of one root.

    The fields have the meaning they have in :class:`RunSnapshot`, for one root
    only. ``not_ready`` tells whether the root met an
    ``ExpansionNotReadyError``.
    """

    not_ready: bool
    cancel_honoured: bool
    expanded: int | None
    selected: int
    committed: int
    failed: int
    callback_failed: int
    rejected: int
    quarantined: int
    deferred: int
    skipped: int
    consumed: int
    branch_failures: int


@dataclass(frozen=True, kw_only=True)
class RootOutcome:
    """How one discovered root ended, as found in ``PluginRunResult.roots``.

    Attributes:
        index: Position of the root in discovery order, from 0.
        ref: The discovered ref.
        status: How the root ended.
        record: The first expander's record, or ``None`` if there is none.
    """

    index: int
    ref: object = field(hash=False)
    status: RootStatus
    record: object | None = field(hash=False)


@dataclass(frozen=True, kw_only=True)
class RunSnapshot:
    """Terminal record of a run.

    Found in the ``run_record`` attribute of ``RunResult``,
    ``PluginRunResult`` and any exception that a run ended with. The refs in
    ``failures`` and ``top_ref`` are the adapter's own objects, not copies.

    Every selected leaf has one outcome, so with ``accounting_complete``::

        selected == committed + failed + callback_failed + rejected
                    + quarantined + deferred + skipped

    Attributes:
        run_id: Identity of the run, as in :class:`RunIdentity`.
        run_id_generated: Whether Ladon generated ``run_id``.
        parent_run_id: The related run, if one was given.
        attempt: The attempt number.
        labels: Read-only copy of the caller's labels.
        plugin_name: The plugin's ``name``.
        adapter_version: The plugin's optional ``version`` attribute.
        ladon_version: Version of Ladon.
        top_ref: The single root ref; ``None`` for a plugin run, or for a plan
            that does not say.
        started_at: When the run started, in UTC. A run planned with a context
            starts when planning does.
        discovered: Refs yielded by discovery, including any discarded
            because discovery failed afterwards. 0 without discovery.
        roots_started: Roots that were run.
        roots_not_ready: Started roots that met an ``ExpansionNotReadyError``,
            whatever their status.
        roots_skipped: Discovered roots that were never started. Their leaves
            are not counted anywhere.
        expanded: Leaves found, before any filter or limit. ``None`` if the
            expansion of a root did not finish, or a plan does not say.
        selected: Leaves left after all filters and limits.
        committed: Leaves whose consume and callback both completed.
        failed: Leaves whose consume failed, fatal errors included.
        callback_failed: Leaves whose callback failed.
        rejected: Leaves for which the sink raised :class:`LeafRejected`.
        quarantined: Leaves for which the sink returned :class:`Quarantined`.
        deferred: Leaves for which the sink raised ``ExpansionNotReadyError``.
        skipped: Selected leaves that never reached the sink.
        consumed: ``committed + callback_failed + quarantined``.
        branch_failures: Branches skipped because an expander failed.
        failures: Every failure, in the order in which they were caught. A
            fatal error is included.
        observer_errors: Always 0 in this version.
        cancel_honoured: Always ``False`` in this version.
        status: How the run ended.
        accounting_complete: ``False`` when a ``KeyboardInterrupt``, a
            cancellation or another non-``Exception`` interrupted the run. The
            counts are then lower bounds.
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
    roots_not_ready: int
    roots_skipped: int
    expanded: int | None
    selected: int
    committed: int
    failed: int
    callback_failed: int
    rejected: int
    quarantined: int
    deferred: int
    skipped: int
    consumed: int
    branch_failures: int
    failures: tuple[CrawlFailure, ...]
    observer_errors: int
    cancel_honoured: bool
    status: RunStatus
    accounting_complete: bool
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
    try:
        message = str(exc)
    except (Exception, asyncio.CancelledError):
        # A second error here would replace the one the run has to propagate.
        message = f"<{type(exc).__name__} without a readable message>"
    return CrawlFailure(
        stage=stage,
        ref=ref,
        parent_ref=parent_ref,
        exc_type=type(exc).__name__,
        message=message,
        reason_category=(
            "input_data"
            if isinstance(exc, InputDataError)
            else "crawler_structural"
        ),
        retryable=_is_retryable(exc),
        ts=ts,
        branch_isolated=branch_isolated,
    )
