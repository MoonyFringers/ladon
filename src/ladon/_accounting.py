"""Internal: what a run counts, and the status and record that follow from it.

The sync and async runners report into a ``RunState`` and one ``RootState``
per root. Neither counts by itself. See ADR-017, parts 7, 8 and 11.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Iterable, Mapping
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
    CrawlFailure,
    EmptyDiscovery,
    LeafContext,
    LeafOutcome,
    LeafRejected,
    PlanAlreadyExecutedError,
    RootCounts,
    RootOutcome,
    RootStatus,
    RunContext,
    RunIdentity,
    RunSnapshot,
    RunStatus,
    make_failure,
)

if TYPE_CHECKING:
    from ladon.runner import PluginRunResult, RunResult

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
    """The outcome fields shared by ``RootCounts`` and ``RunSnapshot``."""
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


class _Stops:
    """What made a run or a root stop early. The first of each kind counts.

    ``fatal`` and ``interruption`` stop the whole run, because the runner
    raises them once the leaves already admitted have finished. ``not_ready``
    only stops the root. ``closed_as`` is the status given to
    ``CrawlPlan.close()``.
    """

    fatal: Exception | None = None
    interruption: BaseException | None = None
    not_ready: ExpansionNotReadyError | None = None
    closed_as: RunStatus | None = None

    @property
    def is_fatal(self) -> bool:
        return self.fatal is not None or self.closed_as is RunStatus.FAILED

    @property
    def is_cancelled(self) -> bool:
        return (
            self.interruption is not None
            or self.closed_as is RunStatus.CANCELLED
        )

    def stopped_by(self, exc: BaseException) -> None:
        if not isinstance(exc, Exception):
            if self.interruption is None:
                self.interruption = exc
        elif self.fatal is None and exc is not self.not_ready:
            self.fatal = exc


class RootState(_Stops):
    """Accounting of one root, from its start to its end."""

    def __init__(self, ref: object, index: int = 0) -> None:
        self.ref = ref
        self.index = index
        self.is_not_ready = False
        self.record: object | None = None
        self.expanded: int | None = None
        self.selected = 0
        self.admitted = 0
        self.outcomes: Counter[LeafOutcome] = Counter()
        # In the order in which they were caught.
        self.failures: list[CrawlFailure] = []
        self.branch_failures = 0
        self.branch_errors: list[str] = []
        self._leaf_problems: dict[int, tuple[str, CrawlFailure]] = {}

    # -- expansion ---------------------------------------------------------

    def carry_forward(
        self, errors: list[str], failures: list[CrawlFailure]
    ) -> None:
        """Take over the branch failures of a plan."""
        self.branch_errors = errors
        self.failures = failures
        self.branch_failures = len(failures)

    def branch_failed(self, leaf: Leaf, exc: Exception) -> None:
        self.branch_failures += 1
        failure = make_failure(
            "expand",
            exc,
            ref=leaf.ref,
            parent_ref=leaf.parent_ref,
            branch_isolated=True,
        )
        self.failures.append(failure)
        self.branch_errors.append(
            f"expander branch '{leaf.ref}': {failure.message}"
        )

    def expansion_raised(
        self, ref: object, parent_ref: object | None, exc: Exception
    ) -> None:
        """Note an error that ends the expansion of this root."""
        if isinstance(exc, ExpansionNotReadyError):
            self.not_ready = exc
            self.is_not_ready = True
            return
        self.stopped_by(exc)
        self.failures.append(
            make_failure("expand", exc, ref=ref, parent_ref=parent_ref)
        )

    # -- leaves ------------------------------------------------------------

    def select(self, leaves: Iterable[Leaf], limit: int) -> list[Leaf]:
        """Fix the leaves to process; ``limit`` 0 means all of them."""
        selected = list(leaves)
        if limit > 0:
            selected = selected[:limit]
        self.selected = len(selected)
        # A plan changed by hand may hold more leaves than were found; then the
        # number found is unknown.
        if self.expanded is not None and self.selected > self.expanded:
            self.expanded = None
        return selected

    def leaf_context(
        self, run: RunIdentity, index: int, leaf: Leaf
    ) -> LeafContext:
        return LeafContext(
            run=run,
            ref=leaf.ref,
            parent_ref=leaf.parent_ref,
            root_index=self.index,
            leaf_index=index,
        )

    @property
    def closed(self) -> bool:
        """Whether no further leaf may reach the sink."""
        return not (
            self.fatal is None
            and self.interruption is None
            and not self.is_not_ready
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

    def raise_stop(self) -> None:
        """Raise what stops the run, if anything does."""
        if self.interruption is not None:
            raise self.interruption
        if self.fatal is not None:
            raise self.fatal

    # The two methods below count before they describe the error: describing it
    # runs adapter code, which may raise, and every leaf admitted needs an
    # outcome.

    def consume_raised(
        self, index: int, leaf: Leaf, exc: Exception
    ) -> LeafOutcome:
        outcome: LeafOutcome = "failed"
        if isinstance(exc, FATAL_PLUGIN_ERRORS):
            self.stopped_by(exc)
        elif isinstance(exc, ExpansionNotReadyError):
            outcome = "deferred"
            if self.not_ready is None:
                self.not_ready = exc
                self.is_not_ready = True
        elif isinstance(exc, LeafRejected):
            outcome = "rejected"
        self.outcomes[outcome] += 1
        if outcome == "failed":
            self._leaf_failed("consume", index, leaf, exc)
        return outcome

    def callback_raised(
        self, index: int, leaf: Leaf, exc: Exception
    ) -> LeafOutcome:
        self.outcomes["callback_failed"] += 1
        self._leaf_failed("callback", index, leaf, exc)
        return "callback_failed"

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
        self.failures.append(failure)
        self._leaf_problems[index] = (
            f"ref[{index}] {stage} failed: {failure.message}",
            failure,
        )

    # -- totals ------------------------------------------------------------

    def all_outcomes(self) -> Counter[LeafOutcome]:
        # Skipped is derived, so that it covers every way of not being admitted.
        skipped = self.selected - self.admitted
        return self.outcomes + Counter[LeafOutcome]({"skipped": skipped})

    def counts(self) -> RootCounts:
        return RootCounts(
            not_ready=self.is_not_ready,
            cancel_honoured=False,
            expanded=self.expanded,
            selected=self.selected,
            branch_failures=self.branch_failures,
            **_leaf_fields(self.all_outcomes()),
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

    Used as a context manager around the run, it attaches the run record to
    any exception that leaves the block.
    """

    def __init__(
        self,
        plugin: Named,
        identity: RunIdentity,
        *,
        top_ref: object | None = None,
    ) -> None:
        # First: a plugin's ``name`` and ``version`` may be slow properties.
        self.started_at = datetime.now(UTC)
        self.identity = identity
        self.name, self.version = plugin_metadata(plugin)
        self.top_ref = top_ref
        self.refs: list[object] = []
        self.roots: list[RootState] = []
        self.intentional_empty: EmptyDiscovery | None = None
        self.discovery_failure: CrawlFailure | None = None
        self._discovery_completed = False

    def __enter__(self) -> RunState:
        return self

    # Not @contextmanager, for the same reason as run.bind_run().
    def __exit__(
        self, exc_type: object, exc: BaseException | None, traceback: object
    ) -> None:
        if exc is None:
            return
        (self.roots[-1] if self.roots else self).stopped_by(exc)
        record = self.record()
        try:
            cast(Any, exc).run_record = record
        except Exception:  # noqa: S110
            # For example a frozen dataclass. The error itself matters more.
            pass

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

    def start_root(self, ref: object) -> RootState:
        root = RootState(ref, len(self.roots))
        self.roots.append(root)
        return root

    # -- the end -----------------------------------------------------------

    def close(self, status: RunStatus) -> RunSnapshot:
        """End a planned run without executing it."""
        self.roots[-1].closed_as = status
        return self.record()

    def record(self) -> RunSnapshot:
        """Return the terminal record. Call it once, when the run ends."""
        # Here because of the import cycle.
        from ladon import __version__

        roots = [root.counts() for root in self.roots]
        outcomes: Counter[LeafOutcome] = Counter()
        for root in self.roots:
            outcomes.update(root.all_outcomes())
        failures = [f for root in self.roots for f in root.failures]
        if self.discovery_failure is not None:
            failures.insert(0, self.discovery_failure)
        expanded = [root.expanded for root in roots]
        stops: list[_Stops] = [self, *self.roots]
        interrupted = any(stop.interruption is not None for stop in stops)
        roots_not_ready = sum(root.not_ready for root in roots)
        branch_failures = sum(root.branch_failures for root in roots)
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
            discovered=len(self.refs),
            roots_started=len(roots),
            roots_not_ready=roots_not_ready,
            roots_skipped=max(0, len(self.known_roots) - len(roots)),
            expanded=(
                None
                if None in expanded
                else sum(count for count in expanded if count is not None)
            ),
            selected=sum(root.selected for root in roots),
            branch_failures=branch_failures,
            failures=tuple(failures),
            observer_errors=0,
            cancel_honoured=False,
            status=status_of(
                outcomes,
                fatal=any(stop.is_fatal for stop in stops),
                cancelled=any(stop.is_cancelled for stop in stops),
                discovery=discovery,
                roots_started=len(roots),
                roots_not_ready=roots_not_ready,
                branch_failures=branch_failures,
            ),
            accounting_complete=not interrupted,
            finished_at=datetime.now(UTC),
            **_leaf_fields(outcomes),
        )

    def result(self) -> RunResult:
        """Return the result of a run with a single root."""
        (root,) = self.roots
        return root.result(self.record())

    def plugin_result(self) -> PluginRunResult:
        # Here because of the import cycle.
        from ladon.runner import PluginRunResult

        record = self.record()
        returned = [
            (index, root)
            for index, root in enumerate(self.roots)
            if not root.is_not_ready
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
            "executed or closed; a plan made with a context runs once"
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
