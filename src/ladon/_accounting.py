"""Internal: what a run counts and tells, and the status that follows from it.

The sync and async runners report into a ``RunState`` and one ``RootState``
per root. Neither counts or sends events by itself. See ADR-017, parts 3, 4, 7,
8, 11 and 14.
"""

from __future__ import annotations

import logging
import os
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import fields, replace
from datetime import UTC, datetime
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    NamedTuple,
    NoReturn,
    Protocol,
    cast,
)

from ladon.plugins.errors import (
    AssetDownloadError,
    ChildListUnavailableError,
    ExpansionNotReadyError,
    PartialExpansionError,
)
from ladon.run import (
    CancellationToken,
    CrawlFailure,
    DiscoveryCompletedEvent,
    DiscoveryFailedEvent,
    EmptyDiscovery,
    FailureEvent,
    LeafContext,
    LeafFinishedEvent,
    LeafOutcome,
    LeafPhaseStartedEvent,
    LeafRejected,
    PlanAlreadyExecutedError,
    PlanningCompletedEvent,
    ProgressEvent,
    Quarantined,
    RootCounts,
    RootFinishedEvent,
    RootOutcome,
    RootStartedEvent,
    RootStatus,
    RunContext,
    RunCounts,
    RunEvent,
    RunFinishedEvent,
    RunIdentity,
    RunObserver,
    RunSnapshot,
    RunStartedEvent,
    RunStatus,
    error_text,
    make_failure,
    run_id_filter,
)

if TYPE_CHECKING:
    from ladon.runner import PluginRunResult, RunConfig, RunResult

logger = logging.getLogger(__name__)
logger.addFilter(run_id_filter)

FATAL_PLUGIN_ERRORS = (
    AssetDownloadError,
    PartialExpansionError,
    ChildListUnavailableError,
)


class Leaf(NamedTuple):
    """A ref found by the expanders. A plan keeps nothing about parents."""

    ref: object
    parent_ref: object | None = None
    parent_record: object | None = None


class EventLog:
    """Numbers the events of one run and hands them to its observer."""

    def __init__(
        self, identity: RunIdentity, observer: RunObserver | None
    ) -> None:
        self._run_id = identity.run_id
        self.observer = observer
        self.observer_errors = 0
        self._seq = 0
        self._warned: set[str] = set()

    def emit(self, event_type: Callable[..., RunEvent], **payload: Any) -> None:
        """Send an event. Only an interruption by the observer is raised."""
        if self.observer is None:
            return
        self._seq += 1
        event = event_type(
            run_id=self._run_id,
            seq=self._seq,
            emitted_at=datetime.now(UTC),
            **payload,
        )
        try:
            self.observer.on_event(event)
        except Exception as exc:
            self.observer_errors += 1
            if event.type in self._warned:
                return
            self._warned.add(event.type)
            text = error_text(exc)
            try:
                logger.warning(
                    "run observer raised on %s, later ones are only counted"
                    " — %s",
                    event.type,
                    text,
                    extra={
                        "event_type": event.type,
                        "error": text,
                        "error_type": type(exc).__name__,
                    },
                )
            except Exception:  # noqa: S110
                # A raising log handler must not make the run lose events.
                pass


class LeafWork:
    """One admitted leaf, and how its consume and callback went."""

    def __init__(self, leaf: Leaf, context: LeafContext) -> None:
        self.leaf = leaf
        self.context = context
        self.outcome: LeafOutcome = "committed"
        self.record: object | None = None
        self.reason: str | None = None
        self.error: Exception | None = None
        self._durations: dict[str, float] = {}

    def stage(self, name: Literal["consume", "callback"]) -> _Stage:
        """Time the block, and note an ``Exception`` instead of raising it."""
        return _Stage(self, name)

    def consumed(self, result: object) -> None:
        if isinstance(result, Quarantined):
            held = cast(Quarantined[object], result)
            self.record, self.reason = held.record, held.reason
            self.outcome = "quarantined"
        else:
            self.record = result

    def stage_ended(
        self, name: str, duration_ms: float, error: Exception | None
    ) -> None:
        self._durations[f"{name}_ms"] = duration_ms
        if error is None:
            return
        self.error = error
        if name == "callback":
            self.outcome = "callback_failed"
        elif isinstance(error, FATAL_PLUGIN_ERRORS):
            self.outcome = "failed"
        elif isinstance(error, ExpansionNotReadyError):
            self.outcome = "deferred"
        elif isinstance(error, LeafRejected):
            self.outcome = "rejected"
            # A subclass may not have called __init__(), or may fail here.
            try:
                reason = getattr(error, "reason", None)
            except Exception:
                reason = None
            self.reason = reason or error_text(error)
        else:
            self.outcome = "failed"

    @property
    def is_fatal(self) -> bool:
        return self.outcome == "failed" and isinstance(
            self.error, FATAL_PLUGIN_ERRORS
        )

    def final_context(self) -> LeafContext:
        return replace(self.context, **cast(Any, self._durations))


# Not @contextmanager, for the same reason as run.bind_run().
class _Stage:
    def __init__(self, work: LeafWork, name: str) -> None:
        self._work = work
        self._name = name

    def __enter__(self) -> None:
        self._started = time.perf_counter()

    def __exit__(
        self, exc_type: object, exc: BaseException | None, traceback: object
    ) -> bool:
        if exc is not None and not isinstance(exc, Exception):
            return False
        duration_ms = (time.perf_counter() - self._started) * 1000
        self._work.stage_ended(self._name, duration_ms, exc)
        return True


def status_of(
    outcomes: Mapping[LeafOutcome, int],
    *,
    fatal: bool = False,
    cancelled: bool = False,
    discovery: Literal["failed", "empty"] | None = None,
    roots_started: int = 1,
    roots_not_ready: int = 0,
    branch_failures: int = 0,
) -> RunStatus:
    """Return the first matching status of ADR-017 part 8, for run or root."""
    succeeded = outcomes.get("committed", 0) + outcomes.get("quarantined", 0)
    unsuccessful = outcomes.get("failed", 0) + outcomes.get(
        "callback_failed", 0
    )
    if fatal:
        return RunStatus.FAILED
    if cancelled:
        return RunStatus.CANCELLED
    if discovery == "failed":
        return RunStatus.DISCOVERY_FAILED
    if discovery == "empty":
        return RunStatus.DISCOVERY_EMPTY
    if unsuccessful and not succeeded and not roots_not_ready:
        return RunStatus.FAILED
    if roots_started and roots_not_ready == roots_started and not succeeded:
        return RunStatus.NOT_READY
    if unsuccessful or branch_failures or roots_not_ready:
        return RunStatus.PARTIAL
    return RunStatus.DONE


def _leaf_fields(outcomes: Mapping[LeafOutcome, int]) -> dict[str, int]:
    """The outcome fields of ``RootCounts``."""
    committed = outcomes.get("committed", 0)
    callback_failed = outcomes.get("callback_failed", 0)
    quarantined = outcomes.get("quarantined", 0)
    return {
        "committed": committed,
        "failed": outcomes.get("failed", 0),
        "callback_failed": callback_failed,
        "rejected": outcomes.get("rejected", 0),
        "quarantined": quarantined,
        "deferred": outcomes.get("deferred", 0),
        "skipped": outcomes.get("skipped", 0),
        "consumed": committed + callback_failed + quarantined,
    }


# The fields of ``RootCounts`` whose sum over all roots is that of the run.
_SUMMED = tuple(
    f.name
    for f in fields(RootCounts)
    if f.name not in ("not_ready", "cancel_honoured")
)


def _plus(
    totals: Mapping[str, int | None], root: RootCounts
) -> dict[str, int | None]:
    sums: dict[str, int | None] = {}
    for name, total in totals.items():
        count: int | None = getattr(root, name)
        # Only ``expanded`` can be unknown, and then the sum is too.
        sums[name] = None if total is None or count is None else total + count
    return sums


class _Stops:
    """What made a run or a root stop early. The first of each kind counts.

    ``fatal`` and ``interruption`` stop the whole run: ``raise_stop()`` raises
    them once the leaves already admitted have finished. ``not_ready``
    only stops the root. ``closed_as`` is the status given to
    ``CrawlPlan.close()``. ``cancel_honoured`` tells whether a checkpoint of
    this run or root found the token set.
    """

    fatal: Exception | None = None
    interruption: BaseException | None = None
    not_ready: ExpansionNotReadyError | None = None
    closed_as: RunStatus | None = None
    cancel_honoured: bool = False
    token: CancellationToken | None = None

    def checkpoint(self) -> bool:
        """Return whether the token stops this run or root, now or before.

        For the places that ADR-017 part 12 lists, and only those. It neither
        logs nor raises: async workers call it while they hold a slot.
        """
        if self.token is not None and self.token.cancelled:
            self.cancel_honoured = True
        return self.cancel_honoured

    @property
    def is_fatal(self) -> bool:
        return self.fatal is not None or self.closed_as is RunStatus.FAILED

    @property
    def is_cancelled(self) -> bool:
        return (
            self.interruption is not None
            or self.closed_as is RunStatus.CANCELLED
            or self.cancel_honoured
        )

    def stopped_by(self, exc: BaseException) -> None:
        if not isinstance(exc, Exception):
            if self.interruption is None:
                self.interruption = exc
        elif self.fatal is None and exc is not self.not_ready:
            self.fatal = exc


class RootState(_Stops):
    """Accounting of one root, from its start to its end."""

    def __init__(
        self,
        ref: object,
        index: int = 0,
        log: EventLog | None = None,
        *,
        record: object | None = None,
        expanded: int | None = None,
        token: CancellationToken | None = None,
    ) -> None:
        self.ref = ref
        self.index = index
        # Planning without a context is not a run, so it has no log.
        self._log = log
        self.token = token
        self.is_not_ready = False
        self.record = record
        self.expanded = expanded
        self.selected = 0
        self.heartbeat: tuple[float | None, int | None] = (None, None)
        # Selected and not admitted yet, by leaf index.
        self._waiting: dict[int, Leaf] = {}
        self.outcomes: Counter[LeafOutcome] = Counter()
        # In the order in which they were caught.
        self.failures: list[CrawlFailure] = []
        self.branch_failures = 0
        self.branch_errors: list[str] = []
        self._leaf_problems: dict[int, tuple[str, CrawlFailure]] = {}

    def emit(self, event_type: Callable[..., RunEvent], **payload: Any) -> None:
        if self._log is not None:
            self._log.emit(event_type, root_index=self.index, **payload)

    def _failed(
        self, failure: CrawlFailure, leaf_index: int | None = None
    ) -> None:
        # In one step, so that failures have the order of their events.
        self.failures.append(failure)
        self.emit(
            FailureEvent,
            failure=failure,
            leaf_index=leaf_index,
            branch_isolated=failure.branch_isolated,
        )

    # -- expansion ---------------------------------------------------------

    def carry_forward(
        self, errors: list[str], failures: list[CrawlFailure]
    ) -> None:
        """Take over the branch failures of a plan."""
        self.branch_errors = errors
        for failure in failures:
            self.branch_failures += 1
            self._failed(failure)

    def branch_failed(self, leaf: Leaf, exc: Exception) -> None:
        failure = make_failure(
            "expand",
            exc,
            ref=leaf.ref,
            parent_ref=leaf.parent_ref,
            branch_isolated=True,
        )
        # Before anything is counted: an interruption here must not leave the
        # failure half counted.
        try:
            ref_text = f"{leaf.ref}"
        except Exception:
            # An error here would lose the failure that is being reported.
            ref_text = f"<{type(leaf.ref).__name__} without readable text>"
        self.branch_failures += 1
        self.branch_errors.append(
            f"expander branch '{ref_text}': {failure.message}"
        )
        self._failed(failure)

    def expansion_raised(
        self, ref: object, parent_ref: object | None, exc: Exception
    ) -> None:
        """Note an error that ends the expansion of this root.

        The checkpoint after expansion is here too, because the error may
        propagate.
        """
        if isinstance(exc, ExpansionNotReadyError):
            self.not_ready = exc
            self.is_not_ready = True
        else:
            self.stopped_by(exc)
            self._failed(
                make_failure("expand", exc, ref=ref, parent_ref=parent_ref)
            )
        self.checkpoint()

    def planned(self) -> None:
        """Tell that planning is complete. Execution goes on with this root."""
        if self._log is not None:
            self._log.emit(PlanningCompletedEvent, expanded=self.expanded)

    # -- leaves ------------------------------------------------------------

    def select(self, leaves: Iterable[Leaf], config: RunConfig) -> list[Leaf]:
        """Fix the leaves to process."""
        self.heartbeat = (
            config.heartbeat_interval_s,
            config.heartbeat_every_leaves,
        )
        selected = list(leaves)
        if config.leaf_limit > 0:
            selected = selected[: config.leaf_limit]
        self.selected = len(selected)
        self._waiting = dict(enumerate(selected))
        # A plan changed by hand may hold more leaves than were found; then the
        # number found is unknown.
        if self.expanded is not None and self.selected > self.expanded:
            self.expanded = None
        self.emit(
            LeafPhaseStartedEvent,
            expanded=self.expanded,
            selected=self.selected,
        )
        return selected

    def admit(self, run: RunIdentity, index: int) -> LeafWork:
        leaf = self._waiting.pop(index)
        context = LeafContext(
            run=run,
            ref=leaf.ref,
            parent_ref=leaf.parent_ref,
            root_index=self.index,
            leaf_index=index,
        )
        return LeafWork(leaf, context)

    @property
    def closed(self) -> bool:
        """Whether no further leaf may reach the sink."""
        return not (
            self.fatal is None
            and self.interruption is None
            and not self.is_not_ready
            and not self.cancel_honoured
        )

    def release_not_ready(self) -> None:
        """Release the exception after a plugin root has finished."""
        self.not_ready = None

    def leaf_escaped(self, exc: BaseException) -> None:
        """Note what left the processing of a leaf, before logging it."""
        # After an interruption, an ``Exception`` that escapes is either a
        # fatal plugin error, noted already, or comes from reporting a leaf.
        if not isinstance(exc, Exception) or self.interruption is None:
            self.stopped_by(exc)

    def leaf_ended(self, work: LeafWork) -> None:
        """Count a leaf and close admission if needed, then send its events.

        An observer that interrupts here only closes admission, so the leaf
        still gets its own event.
        """
        # Counted before the error is described: that runs adapter code, which
        # may raise, and every leaf admitted needs an outcome.
        self.outcomes[work.outcome] += 1
        error, index = work.error, work.context.leaf_index
        if work.is_fatal and error is not None:
            self.stopped_by(error)
        elif isinstance(error, ExpansionNotReadyError) and (
            work.outcome == "deferred" and not self.is_not_ready
        ):
            self.not_ready = error
            self.is_not_ready = True
        try:
            if error is not None and work.outcome == "failed":
                self._leaf_failed("consume", index, work.leaf, error)
            elif error is not None and work.outcome == "callback_failed":
                self._leaf_failed("callback", index, work.leaf, error)
        except BaseException as exc:
            self.leaf_escaped(exc)
        try:
            self._leaf_finished(
                index,
                work.leaf,
                work.outcome,
                ctx=work.final_context(),
                record=work.record,
                reason=work.reason,
            )
        except BaseException as exc:
            self.leaf_escaped(exc)

    def _leaf_finished(
        self,
        index: int,
        leaf: Leaf,
        outcome: LeafOutcome,
        *,
        ctx: LeafContext | None = None,
        record: object | None = None,
        reason: str | None = None,
    ) -> None:
        self.emit(
            LeafFinishedEvent,
            leaf_index=index,
            ref=leaf.ref,
            outcome=outcome,
            ctx=ctx,
            record=record,
            reason=reason,
        )

    def _leaf_failed(
        self,
        stage: Literal["consume", "callback"],
        index: int,
        leaf: Leaf,
        exc: Exception,
    ) -> None:
        failure = make_failure(
            stage, exc, ref=leaf.ref, parent_ref=leaf.parent_ref
        )
        self._leaf_problems[index] = (
            f"ref[{index}] {stage} failed: {failure.message}",
            failure,
        )
        self._failed(failure, index)

    def skip_waiting(self) -> Iterator[None]:
        """Count the leaves never admitted, one per step."""
        for index, leaf in self._waiting.items():
            self.outcomes["skipped"] += 1
            self._leaf_finished(index, leaf, "skipped")
            yield

    def release_waiting(self) -> None:
        self._waiting = {}

    # -- totals ------------------------------------------------------------

    def counts(self) -> RootCounts:
        return RootCounts(
            not_ready=self.is_not_ready,
            cancel_honoured=self.cancel_honoured,
            expanded=self.expanded,
            selected=self.selected,
            branch_failures=self.branch_failures,
            **_leaf_fields(self.outcomes),
        )

    def status(self) -> RootStatus:
        return RootStatus(
            status_of(
                self.outcomes,
                fatal=self.is_fatal,
                cancelled=self.is_cancelled,
                roots_not_ready=int(self.is_not_ready),
                branch_failures=self.branch_failures,
            ).value
        )

    def result(self, run_record: RunSnapshot) -> RunResult:
        # Here because of the import cycle.
        from ladon.runner import RunResult

        counts = self.counts()
        problems = [
            self._leaf_problems[index] for index in sorted(self._leaf_problems)
        ]
        return RunResult(
            record=self.record,
            leaves_consumed=counts.consumed,
            committed=counts.committed,
            leaves_failed=counts.failed,
            errors=(*self.branch_errors, *(text for text, _ in problems)),
            failures=(
                *self.failures[: self.branch_failures],
                *(failure for _, failure in problems),
            ),
            run_record=run_record,
        )


def _attach(record: RunSnapshot, exc: BaseException) -> None:
    try:
        cast(Any, exc).run_record = record
    except Exception:  # noqa: S110
        # For example a frozen dataclass. The error itself matters more.
        pass


class Named(Protocol):
    """What a sync and an async plugin share that ``RunState`` reads."""

    @property
    def name(self) -> str: ...


def plugin_metadata(plugin: Named) -> tuple[str, str | None]:
    """Return a plugin's name and its optional version."""
    name = plugin.name
    # A version that cannot be read must not stop a run.
    try:
        version = getattr(plugin, "version", None)
        return name, None if version is None else str(version)
    except Exception:
        return name, None


class RunState(_Stops):
    """Accounting of one run.

    Used as a context manager around the run, it ends the run if an exception
    leaves the block, and attaches the run record to it. ``result()``,
    ``plugin_result()`` and ``close()`` end the run too. Whatever comes first
    does it, and the others find the record.
    """

    def __init__(
        self,
        plugin: Named,
        identity: RunIdentity,
        context: RunContext | None = None,
        *,
        top_ref: object | None = None,
    ) -> None:
        # First: a plugin's ``name`` and ``version`` may be slow properties.
        self.started_at = datetime.now(UTC)
        self._last_progress = time.perf_counter()
        self._leaves_since_progress = 0
        self.log = EventLog(
            identity, None if context is None else context.observer
        )
        self.token = None if context is None else context.cancel
        self.identity = identity
        self.name, self.version = plugin_metadata(plugin)
        self.top_ref = top_ref
        self.refs: list[object] = []
        self.roots: list[RootState] = []
        self.intentional_empty: EmptyDiscovery | None = None
        self.discovery_failure: CrawlFailure | None = None
        self._discovery_completed = False
        # The root that has started and not finished.
        self._open_root: RootState | None = None
        # Of the finished roots.
        self._roots_not_ready = 0
        self._totals: dict[str, int | None] = dict.fromkeys(_SUMMED, 0)
        self._snapshot: RunSnapshot | None = None

    def begin(self) -> None:
        """Send ``run_started``, as the first step inside the ``with`` block.

        Not done by ``__enter__()``: an observer may interrupt even this event,
        and then the run still needs its end.
        """
        # Here because of the import cycle.
        from ladon import __version__

        self.log.emit(
            RunStartedEvent,
            identity=self.identity,
            plugin_name=self.name,
            adapter_version=self.version,
            ladon_version=__version__,
            top_ref=self.top_ref,
            started_at=self.started_at,
        )

    def __enter__(self) -> RunState:
        return self

    # Not @contextmanager, for the same reason as run.bind_run().
    def __exit__(
        self, exc_type: object, exc: BaseException | None, traceback: object
    ) -> None:
        if exc is None:
            return
        # An exception after the end, such as the not-ready error that
        # ``result()`` raises, cannot change how the run ended.
        if self._snapshot is None:
            self._stopped_by(exc)
        record = self._finish()
        interruption = self._first("interruption")
        if interruption is None or not isinstance(exc, Exception):
            _attach(record, exc)
            return
        # An observer interrupted the end of a run that was failing.
        _attach(record, interruption)
        raise interruption

    def _stopped_by(self, exc: BaseException) -> None:
        # The status of a finished root is fixed, so that a later exception
        # belongs to the run.
        (self._open_root or self).stopped_by(exc)

    def _first(self, kind: Literal["fatal", "interruption"]) -> Any:
        # What stopped an earlier root would have ended the run.
        for stops in (*self.roots[-1:], self):
            if (exc := getattr(stops, kind)) is not None:
                return exc
        return None

    def raise_stop(self) -> None:
        """Raise what stops the run, if anything does."""
        for kind in ("interruption", "fatal"):
            if (stop := self._first(kind)) is not None:
                raise stop

    # -- discovery ---------------------------------------------------------

    def read(self, found: Iterable[object] | EmptyDiscovery) -> None:
        """Read what ``discover()`` returned, inside the caller's ``try``."""
        if isinstance(found, EmptyDiscovery):
            self.intentional_empty = found
        else:
            # One by one, so that the refs read before an error are counted.
            for ref in found:
                self.refs.append(ref)
        self._discovery_completed = True

    def discovery_raised(self, exc: Exception) -> None:
        self.discovery_failure = make_failure(
            "discover", exc, ref=None, parent_ref=None
        )
        self.log.emit(
            DiscoveryFailedEvent,
            roots=len(self.refs),
            failure=self.discovery_failure,
        )

    def discovery_completed(self) -> None:
        empty = self.intentional_empty
        self.log.emit(
            DiscoveryCompletedEvent,
            roots=len(self.refs),
            outcome=(
                "empty_intentional"
                if empty is not None
                else "found" if self.refs else "empty_unexplained"
            ),
            reason=None if empty is None else empty.reason,
        )

    @property
    def unexplained_empty(self) -> bool:
        return (
            self._discovery_completed
            and not self.refs
            and self.intentional_empty is None
        )

    @property
    def known_roots(self) -> tuple[object, ...]:
        """The refs to run: none unless discovery completed."""
        return tuple(self.refs) if self._discovery_completed else ()

    def start_root(
        self,
        ref: object,
        *,
        record: object | None = None,
        expanded: int | None = None,
    ) -> RootState:
        """Start a root; ``record`` and ``expanded`` are known for a plan."""
        root = RootState(
            ref,
            len(self.roots),
            self.log,
            record=record,
            expanded=expanded,
            token=self.token,
        )
        self.roots.append(root)
        self._open_root = root
        root.emit(RootStartedEvent, ref=ref)
        return root

    # -- leaves ------------------------------------------------------------

    def leaf_ended(self, root: RootState, work: LeafWork) -> None:
        """Count a leaf and send its events. Whatever they raise is noted."""
        root.leaf_ended(work)
        try:
            self._beat(root)
        except BaseException as exc:
            root.leaf_escaped(exc)

    def _beat(self, root: RootState) -> None:
        """Send ``progress`` after a finished leaf, if it is due."""
        if self.log.observer is None:
            return
        interval_s, every_leaves = root.heartbeat
        now = time.perf_counter()
        self._leaves_since_progress += 1
        if (interval_s is None or now - self._last_progress < interval_s) and (
            every_leaves is None or self._leaves_since_progress < every_leaves
        ):
            return
        self._last_progress = now
        self._leaves_since_progress = 0
        self.log.emit(ProgressEvent, counts=self.counts())

    # -- the end -----------------------------------------------------------

    def finish_root(self) -> None:
        """End a root of a plugin run, and raise what stops the run."""
        self._finish_root()
        self.roots[-1].release_not_ready()
        self.raise_stop()

    def _finish_root(self) -> None:
        root = self._open_root
        if root is None:
            return
        try:
            for _ in root.skip_waiting():
                self._beat(root)
        except BaseException as exc:
            # The other waiting leaves get no event: a second Ctrl-C has to
            # end a run that still has many of them.
            root.stopped_by(exc)
        root.release_waiting()
        counts = root.counts()
        self._open_root = None
        self._roots_not_ready += counts.not_ready
        self._totals = _plus(self._totals, counts)
        try:
            root.emit(
                RootFinishedEvent,
                ref=root.ref,
                status=RunStatus(root.status().value),
                counts=counts,
            )
        except BaseException as exc:
            self.stopped_by(exc)

    def _finish(self) -> RunSnapshot:
        """End the run if it has not ended, and return its record.

        What the observer raises meanwhile is noted, for ``raise_stop()``.
        """
        self._finish_root()
        if self._snapshot is None:
            self._snapshot = self._record()
            try:
                self.log.emit(RunFinishedEvent, record=self._snapshot)
            except BaseException as exc:
                self.stopped_by(exc)
        return self._snapshot

    def finish(self) -> RunSnapshot:
        """End the run and return its record, or raise what stops the run."""
        record = self._finish()
        self.raise_stop()
        return record

    def close(self, status: RunStatus) -> RunSnapshot:
        """End a planned run without executing it."""
        self.roots[-1].closed_as = status
        return self.finish()

    @property
    def is_stopped_by_token(self) -> bool:
        return any(stop.cancel_honoured for stop in (self, *self.roots))

    def counts(self) -> RunCounts:
        """What the run has counted so far."""
        root = self._open_root
        return RunCounts(
            discovered=len(self.refs),
            roots_started=len(self.roots),
            roots_not_ready=self._roots_not_ready,
            # Which roots are never started is known only at the end.
            roots_skipped=0,
            observer_errors=self.log.observer_errors,
            **cast(
                Any,
                (
                    self._totals
                    if root is None
                    else _plus(self._totals, root.counts())
                ),
            ),
        )

    def _record(self) -> RunSnapshot:
        # Here because of the import cycle.
        from ladon import __version__

        counts = replace(
            self.counts(),
            roots_skipped=max(0, len(self.known_roots) - len(self.roots)),
        )
        failures = [f for root in self.roots for f in root.failures]
        if self.discovery_failure is not None:
            failures.insert(0, self.discovery_failure)
        stops: list[_Stops] = [self, *self.roots]
        discovery: Literal["failed", "empty"] | None = None
        if self.discovery_failure is not None:
            discovery = "failed"
        elif self.unexplained_empty:
            discovery = "empty"
        return RunSnapshot(
            run_id=self.identity.run_id,
            run_id_generated=self.identity.run_id_generated,
            parent_run_id=self.identity.parent_run_id,
            attempt=self.identity.attempt,
            labels=self.identity.labels,
            plugin_name=self.name,
            adapter_version=self.version,
            ladon_version=__version__,
            top_ref=self.top_ref,
            started_at=self.started_at,
            failures=tuple(failures),
            cancel_honoured=self.is_stopped_by_token,
            status=status_of(
                {
                    "committed": counts.committed,
                    "quarantined": counts.quarantined,
                    "failed": counts.failed,
                    "callback_failed": counts.callback_failed,
                },
                fatal=any(stop.is_fatal for stop in stops),
                cancelled=any(stop.is_cancelled for stop in stops),
                discovery=discovery,
                roots_started=counts.roots_started,
                roots_not_ready=counts.roots_not_ready,
                branch_failures=counts.branch_failures,
            ),
            accounting_complete=self._first("interruption") is None,
            finished_at=datetime.now(UTC),
            **cast(Any, vars(counts)),
        )

    def result(self, plan_record: object | None = None) -> RunResult:
        """Return the result of a run with a single root, or raise not-ready.

        ``plan_record`` is for an execution stopped before its root started.
        """
        root = (
            self.roots[0]
            if self.roots
            else RootState(self.top_ref, record=plan_record)
        )
        record = self.finish()
        if root.not_ready is not None:
            raise root.not_ready
        return root.result(record)

    def plugin_result(self) -> PluginRunResult:
        # Here because of the import cycle.
        from ladon.runner import PluginRunResult

        record = self.finish()
        returned = [
            (index, root)
            for index, root in enumerate(self.roots)
            # Not the record: an expander may return None as one.
            if not root.is_not_ready and root.expanded is not None
        ]
        return PluginRunResult.from_runs(
            tuple(root.ref for _, root in returned),
            tuple(root.result(record) for _, root in returned),
            run_record=record,
            roots=self._root_outcomes(),
            indices=tuple(index for index, _ in returned),
        )

    def _root_outcomes(self) -> tuple[RootOutcome, ...]:
        started = len(self.roots)
        return tuple(
            (
                RootOutcome(
                    index=index,
                    ref=ref,
                    status=self.roots[index].status(),
                    record=self.roots[index].record,
                )
                if index < started
                else RootOutcome(
                    index=index, ref=ref, status=RootStatus.SKIPPED, record=None
                )
            )
            for index, ref in enumerate(self.known_roots)
        )


class PlanLifecycle:
    """The one run of a plan made with a context.

    The plan and all plans derived from it share this object. Planning started
    ``run``, and whoever gets the claim ends it.
    """

    def __init__(self, context: RunContext, run: RunState) -> None:
        self.context = context
        self.identity = run.identity
        self._planned_by = (run.name, run.version)
        self._pid = os.getpid()
        # Holds the run until it is claimed. list.pop() is atomic, also without
        # the GIL, so only one of several threads gets it. No other reference
        # to the run is kept: after a fatal error it holds the traceback, and
        # so the plugin and the client.
        self._claim = [run]

    def check_open(self) -> None:
        # A forked process has its own copy of the claim.
        if os.getpid() != self._pid:
            raise ValueError(
                "a CrawlPlan made with a context can only be executed or "
                "closed in the process that planned it; plan without a "
                "context and pass context= to the execution"
            )
        if not self._claim:
            raise self._already_executed()

    def claim(self) -> RunState:
        """Return the run to the first caller, and raise for every other."""
        try:
            return self._claim.pop()
        except IndexError:
            raise self._already_executed() from None

    def _already_executed(self) -> PlanAlreadyExecutedError:
        return PlanAlreadyExecutedError(
            f"run {self.identity.run_id!r} of this CrawlPlan was already "
            "executed or closed, or stopped while planning; a plan made with "
            "a context runs once"
        )

    def check_plugin(self, plugin: Named) -> None:
        given = plugin_metadata(plugin)
        if given != self._planned_by:
            raise ValueError(
                "the plan was made by another plugin: planned with (name, "
                f"version) {self._planned_by!r}, executed with {given!r}"
            )

    def __deepcopy__(self, memo: dict[int, Any]) -> PlanLifecycle:
        # For dataclasses.asdict(). A deep copy of a plan has another context
        # object, so execution refuses it.
        return self

    def __reduce__(self) -> NoReturn:
        raise TypeError(
            "a CrawlPlan made with a context cannot be pickled, because its "
            "run can only be executed once; plan without context= and pass "
            "the context when executing"
        )
