"""Ladon crawl runner — the core orchestrator.

The runner drives the crawl loop for a single top-level ref:
  1. Traverse plugin.expanders in order, each expanding the refs
     produced by the previous one (multi-level tree traversal).
  2. For each leaf ref produced by the last expander, call
     plugin.sink.consume().
  3. Invoke ``on_leaf`` callback after each successful consume, unless the
     sink quarantined the record.

Persistence (DB writes, file serialization) is the caller's
responsibility and is injected via the ``on_leaf`` callback. The runner
itself has no DB dependency.

``ExpansionNotReadyError`` stops the root that raised it, from an expander or
from the sink. ``run_plugin`` continues with the next root; the single-root
functions raise it again, with the run record attached, and the caller should
retry on a later schedule.

A ``CancellationToken`` is looked at only between two pieces of work, at the six
checkpoints of ADR-017 part 12. A run that it stops returns normally.

What a run counts and tells its observer, and the status and record that follow
from it, is in ``ladon._accounting``. The async runner shares it, and the helpers
below.

The plan/execute split (v0.3):
  ``plan_crawl_sync`` runs Phase 1 only and returns a ``CrawlPlan``.
  ``execute_plan_sync`` runs Phase 3 against an existing plan.
  ``run_crawl`` remains a self-contained Phase 1+3 entry point with the
  original ``on_leaf(leaf_record, parent_record)`` contract.
  ``execute_plan_sync``'s ``on_planned_leaf`` receives
  ``(leaf_record, leaf_ref)`` per ADR-016 and ADR-015 — different from
  ``run_crawl``'s contract.
"""

from __future__ import annotations

import logging
import sys
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Generic, Literal

from typing_extensions import TypeVar

from ladon._accounting import (
    FATAL_PLUGIN_ERRORS,
    Leaf,
    LeafWork,
    Named,
    PlanLifecycle,
    RootState,
    RunState,
)
from ladon.networking.protocols import SyncHttpClientProtocol
from ladon.plugins.errors import (
    ChildListUnavailableError,
    ExpansionNotReadyError,
    LeafUnavailableError,
    PartialExpansionError,
)
from ladon.plugins.protocol import CrawlPlugin
from ladon.run import (
    CrawlFailure,
    InputDataError,
    LeafOutcome,
    RootOutcome,
    RunContext,
    RunIdentity,
    RunSnapshot,
    RunStatus,
    bind_leaf,
    bind_run,
    make_identity,
    run_id_filter,
)

LeafRefT = TypeVar("LeafRefT", default=object)
LeafRecordT = TypeVar("LeafRecordT", default=object)
ParentT = TypeVar("ParentT", default=object)
PlannedLeafRefT = TypeVar("PlannedLeafRefT", default=object)

OnLeafCallback = Callable[[LeafRecordT, ParentT], None]
OnPlannedLeafCallback = Callable[[LeafRecordT, PlannedLeafRefT], None]

logger = logging.getLogger(__name__)
logger.addFilter(run_id_filter)


def log_leaf_exception(
    exc: BaseException, ref_index: int, plugin_name: str
) -> None:
    """Log a leaf exception other than ``LeafUnavailableError`` consistently.

    A non-fatal ``InputDataError`` is an expected condition, so it is only a
    warning.
    """
    message = (
        "leaf consume failed — ref[%d] error=%s"
        if isinstance(exc, Exception)
        else "leaf task did not complete — ref[%d] error=%s"
    )
    expected = isinstance(exc, InputDataError) and not isinstance(
        exc, FATAL_PLUGIN_ERRORS
    )
    logger.log(
        logging.WARNING if expected else logging.ERROR,
        message,
        ref_index,
        exc,
        extra={
            "plugin": plugin_name,
            "ref_index": ref_index,
            "error": str(exc),
            "error_type": type(exc).__name__,
        },
    )


def log_leaf_problem(
    log: logging.Logger,
    plugin_name: str,
    index: int,
    leaf: Leaf,
    outcome: LeafOutcome,
    exc: Exception,
    *,
    planned: bool,
) -> None:
    """Internal: log a leaf whose consume or callback raised."""
    level = logging.WARNING
    if outcome == "callback_failed":
        what = f"{'on_planned_leaf' if planned else 'on_leaf'} callback failed"
    elif outcome == "rejected":
        level, what = logging.INFO, "leaf rejected"
    elif outcome == "deferred":
        level, what = logging.INFO, "leaf not ready"
    elif isinstance(exc, LeafUnavailableError) and not isinstance(
        exc, FATAL_PLUGIN_ERRORS
    ):
        what = "leaf unavailable"
    else:
        log_leaf_exception(exc, index, plugin_name)
        return
    parent = ""
    if not planned:
        # Large records (e.g. stories with many comment IDs) can have a
        # kilobyte-long repr.
        text = repr(leaf.parent_record)
        parent = f" parent={text if len(text) <= 120 else text[:117] + '...'}"
    log.log(
        level,
        what + " — ref[%d]%s error=%s",
        index,
        parent,
        exc,
        extra={
            "plugin": plugin_name,
            "ref_index": index,
            "error": str(exc),
            "error_type": type(exc).__name__,
        },
    )


def log_branch_failure(
    log: logging.Logger, plugin_name: str, ref: object, exc: Exception
) -> None:
    """Internal: log an expander branch that is skipped."""
    log.warning(
        "expander branch failed",
        extra={
            "plugin": plugin_name,
            "ref": str(ref),
            "error": str(exc),
            "error_type": type(exc).__name__,
        },
    )


def log_root_end(
    log: logging.Logger, what: str, plugin_name: str, root: RootState
) -> None:
    """Internal: log the end of a root that did not raise a fatal error."""
    if root.not_ready is not None:
        log.info(
            "%s stopped, not ready — %s",
            what,
            root.not_ready,
            extra={"plugin": plugin_name, "error": str(root.not_ready)},
        )
        return
    counts = root.counts()
    log.info(
        f"{what} {'cancelled' if root.cancel_honoured else 'finished'}",
        extra={
            "plugin": plugin_name,
            "leaves_consumed": counts.consumed,
            "leaves_persisted": counts.committed,
            "leaves_failed": counts.failed,
        },
    )


def report_progress(
    log: logging.Logger,
    on_progress: Callable[[int, int], None] | None,
    plugin_name: str,
    index: int,
    done: int,
    total: int,
) -> None:
    """Internal: call ``on_progress``, logging an ``Exception`` it raises."""
    if on_progress is None:
        return
    try:
        on_progress(done, total)
    except Exception as exc:
        log.warning(
            "on_progress callback raised — ref[%d]: %s",
            index,
            exc,
            extra={"plugin": plugin_name, "ref_index": index},
        )


class LeafPhase:
    """Internal: what both runners do around the work on each leaf of a root.

    ``with phase.admit(index) as work:`` binds the leaf. When the block
    ends, the leaf is counted, told to the observer, logged and reported to
    ``on_progress``, in this order and without an ``await`` in between. The
    block never raises: what stops the run is noted in ``root``.
    """

    def __init__(
        self,
        run: RunState,
        root: RootState,
        log: logging.Logger,
        total: int,
        *,
        planned: bool,
        on_progress: Callable[[int, int], None] | None,
    ) -> None:
        self._run = run
        self._root = root
        self._log = log
        self._total = total
        self._planned = planned
        self._on_progress = on_progress
        self._done = 0

    def admit(self, index: int) -> _AdmittedLeaf:
        return _AdmittedLeaf(self, self._root.admit(self._run.identity, index))

    def ended(self, work: LeafWork, exc: BaseException | None) -> None:
        """End a leaf; ``exc`` is an interruption that left its work."""
        root, index = self._root, work.context.leaf_index
        try:
            try:
                if exc is not None:
                    raise exc
                self._run.leaf_ended(root, work)
                if work.error is not None:
                    # Raised again, so that an error of the logging has it as
                    # its context.
                    try:
                        raise work.error
                    except Exception as error:
                        # Bound, so that a logging filter can tell the leaf.
                        with bind_leaf(work.context):
                            log_leaf_problem(
                                self._log,
                                self._run.name,
                                index,
                                work.leaf,
                                work.outcome,
                                error,
                                planned=self._planned,
                            )
                        if work.is_fatal:
                            # So that on_progress has it as its context.
                            raise
            except BaseException as escaped:
                root.leaf_escaped(escaped)
                if not isinstance(escaped, Exception):
                    with bind_leaf(work.context):
                        log_leaf_exception(escaped, index, self._run.name)
                raise
            finally:
                self._done += 1
                report_progress(
                    self._log,
                    self._on_progress,
                    self._run.name,
                    index,
                    self._done,
                    self._total,
                )
        except BaseException as escaped:
            root.leaf_escaped(escaped)
        finally:
            # Its traceback leads back to ``work``, which would keep the leaf
            # in memory until the next garbage collection.
            work.error = None


# Not @contextmanager, for the same reason as run.bind_run().
class _AdmittedLeaf:
    def __init__(self, phase: LeafPhase, work: LeafWork) -> None:
        self._phase = phase
        self._work = work
        self._binding = bind_leaf(work.context)

    def __enter__(self) -> LeafWork:
        self._binding.__enter__()
        return self._work

    def __exit__(
        self, exc_type: object, exc: BaseException | None, traceback: object
    ) -> bool:
        # First, because an observer is not part of the work on the leaf.
        self._binding.__exit__()
        self._phase.ended(self._work, exc)
        return True


class _DeprecatedErrors:
    """Data descriptor behind the deprecated ``errors`` dataclass fields.

    Reads by ``dataclasses`` (``replace()``, ``asdict()``) and by the generated
    comparison, ``repr`` and hash methods do not warn, because their caller did
    not ask for ``errors``.
    """

    def __get__(
        self, instance: object | None, owner: type | None = None
    ) -> object:
        if instance is None:
            # Like any field without a default. Returning the descriptor would
            # make it the default of a subclass that redeclares the field.
            raise AttributeError("errors")
        caller = sys._getframe(1)  # pyright: ignore[reportPrivateUsage]
        if caller.f_globals.get(
            "__name__"
        ) != "dataclasses" and caller.f_code.co_name not in (
            "__eq__",
            "__repr__",
            "__hash__",
        ):
            warnings.warn(
                "the 'errors' field is deprecated; read 'failures' instead "
                "(on a PluginRunResult, 'run_record.failures')",
                DeprecationWarning,
                stacklevel=2,
            )
        try:
            return instance.__dict__["errors"]
        except KeyError:
            raise AttributeError("errors") from None

    def __set__(self, instance: object, value: object) -> None:
        instance.__dict__["errors"] = value


def _warn_leaves_persisted() -> None:
    warnings.warn(
        "'leaves_persisted' is deprecated; read 'committed' instead",
        DeprecationWarning,
        stacklevel=3,
    )


def read_errors(
    source: CrawlPlan[Any] | RunResult | PluginRunResult,
) -> tuple[str, ...]:
    """Internal: read the deprecated ``errors`` without a warning."""
    stored = vars(source)
    # A subclass may have replaced the field, for example with a property.
    return stored["errors"] if "errors" in stored else source.errors


@dataclass(frozen=True)
class CrawlPlan(Generic[LeafRefT]):
    """Immutable output of ``plan_crawl_sync()`` / ``plan_crawl()``.

    Carries the top-level record, all leaf refs collected during Phase 1
    tree traversal, and any branch failures that occurred.  Use
    ``excluding()`` and ``limited_to()`` to derive filtered variants
    before passing to ``execute_plan_sync()`` / ``execute_plan()``.

    ``failures`` holds one :class:`~ladon.run.CrawlFailure` per skipped
    branch. In a plan made by hand, each must have ``stage="expand"`` and
    ``branch_isolated=True``; execution rejects any other.

    ``errors`` has the same failures as strings. Reading it is deprecated.

    ``context`` is set by planning with ``context=``. Such a plan is the first
    half of a run, which executing it or ``close()`` ends. This works once:
    filtered plans and copies share the run, and a later call raises
    :class:`~ladon.run.PlanAlreadyExecutedError`. Only ``leaves`` are taken
    from the plan that is executed; its other fields describe the run and
    changing them has no effect on it. Such a plan must be executed in the
    process that planned it. It cannot be pickled, and a deep copy of it cannot
    be executed. ``context`` cannot be set by hand: execution
    rejects a plan whose ``context`` planning did not put there.

    A plan without a context can be executed any number of times. Each time is
    a run of its own.

    ``top_ref`` is the ref that was planned and ``expanded`` the number of
    leaves found, which the filters do not change. Both go into the run
    record. They are ``None`` in a plan made by hand that does not set them.

    ``run_record`` is set only if a :class:`~ladon.run.CancellationToken`
    stopped planning. The run has ended then: the plan has no leaves, and
    executing or closing it raises
    :class:`~ladon.run.PlanAlreadyExecutedError`. Its ``record`` is ``None`` if
    the first expander was not called. ``run_record`` is ignored by ``==`` and
    ``hash()``.
    """

    record: object | None
    leaves: tuple[LeafRefT, ...]
    errors: tuple[str, ...]
    # Keyword-only, so that subclasses can still add required fields.
    failures: tuple[CrawlFailure, ...] = field(default=(), kw_only=True)
    context: RunContext | None = field(default=None, kw_only=True)
    top_ref: object | None = field(default=None, hash=False, kw_only=True)
    expanded: int | None = field(default=None, kw_only=True)
    run_record: RunSnapshot | None = field(
        default=None, compare=False, kw_only=True
    )
    _lifecycle: PlanLifecycle | None = field(
        default=None, compare=False, repr=False, kw_only=True
    )

    def excluding(
        self, predicate: Callable[[LeafRefT], bool]
    ) -> CrawlPlan[LeafRefT]:
        """Return a new plan with leaves for which predicate is True removed."""
        # Not dataclasses.replace(): it would call a subclass's constructor.
        return CrawlPlan(
            record=self.record,
            leaves=tuple(ref for ref in self.leaves if not predicate(ref)),
            errors=read_errors(self),
            failures=self.failures,
            context=self.context,
            top_ref=self.top_ref,
            expanded=self.expanded,
            run_record=self.run_record,
            _lifecycle=self._lifecycle,
        )

    def limited_to(self, n: int) -> CrawlPlan[LeafRefT]:
        """Return a new plan capped at the first n leaves.

        ``n`` must be a positive integer; ``0`` and negative values raise
        ``ValueError``.  To apply no cap, simply do not call
        ``limited_to()``.

        Note: if you also pass ``RunConfig(leaf_limit=k)`` to
        ``execute_plan_sync()`` / ``execute_plan()``, both caps are applied
        independently — the tighter of the two wins.
        """
        if n <= 0:
            raise ValueError(
                f"limited_to() requires a positive integer; got {n}. "
                "To apply no cap, don't call limited_to()."
            )
        return CrawlPlan(
            record=self.record,
            leaves=self.leaves[:n],
            errors=read_errors(self),
            failures=self.failures,
            context=self.context,
            top_ref=self.top_ref,
            expanded=self.expanded,
            run_record=self.run_record,
            _lifecycle=self._lifecycle,
        )

    def close(
        self,
        *,
        status: Literal[
            RunStatus.CANCELLED, RunStatus.FAILED, "cancelled", "failed"
        ],
    ) -> RunSnapshot:
        """End the run of a plan made with a context, without executing it.

        Use ``cancelled`` if you no longer want the plan, and ``failed`` if
        something outside Ladon went wrong. It also works for a plan made by
        ``plan_crawl()``, and is not a coroutine.

        Returns:
            The run record, with no leaf selected.

        Raises:
            PlanAlreadyExecutedError: The plan, or one that shares its run, was
                executed or closed before, or planning was stopped.
            ValueError: The plan was made without a context, its ``context``
                was changed after planning, ``status`` is another status, or
                this is not the process that made the plan.
        """
        lifecycle = self._open_lifecycle()
        if lifecycle is None:
            raise ValueError(
                "only a CrawlPlan made with a context can be closed; without "
                "one, no run has started"
            )
        if status not in (RunStatus.CANCELLED, RunStatus.FAILED):
            raise ValueError(
                f"status must be 'cancelled' or 'failed', got {status!r}"
            )
        # Nothing that can fail may follow the claim.
        closed_as = RunStatus(status)
        run = lifecycle.claim()
        with bind_run(run.identity), run:
            return run.close(closed_as)

    def _open_lifecycle(self) -> PlanLifecycle | None:
        """Return the lifecycle, after checking that its run can still end."""
        lifecycle = self._lifecycle
        # By identity, not equality: two equal contexts without a run ID
        # still describe two different runs.
        if self.context is not (
            None if lifecycle is None else lifecycle.context
        ):
            raise ValueError(
                "CrawlPlan.context is not the context the plan was made "
                "with; pass context= when planning instead of setting it"
            )
        if lifecycle is not None:
            lifecycle.check_open()
        return lifecycle

    def check_executable(
        self,
        plugin: Named,
        context: RunContext | None,
    ) -> RunIdentity:
        """Internal: return the identity to execute this plan under.

        Raises ``ValueError`` if the plan cannot be executed with these
        arguments. It changes nothing: ``claim_run()`` takes the claim.
        """
        lifecycle = self._open_lifecycle()
        if lifecycle is None:
            self.check_failures()
            return make_identity(context)
        if context is not None and context is not lifecycle.context:
            raise ValueError(
                "context= differs from the context the plan was made with; "
                "omit it to execute under the plan's own"
            )
        self.check_failures()
        lifecycle.check_plugin(plugin)
        return lifecycle.identity

    def claim_run(
        self,
        plugin: Named,
        identity: RunIdentity,
        context: RunContext | None,
    ) -> RunState:
        """Internal: return the run that executes this plan.

        It is the run that planning started, or else a new one.
        """
        if self._lifecycle is None:
            return RunState(plugin, identity, context, top_ref=self.top_ref)
        return self._lifecycle.claim()

    def check_failures(self) -> None:
        """Internal: raise ``ValueError`` if ``failures`` are not all branches."""
        for failure in self.failures:
            if failure.stage != "expand" or failure.branch_isolated is not True:
                raise ValueError(
                    "CrawlPlan.failures may only hold isolated expansion "
                    "failures (stage='expand', branch_isolated=True); got "
                    f"stage={failure.stage!r}, "
                    f"branch_isolated={failure.branch_isolated!r}"
                )

    def carried_forward(
        self, started_at: datetime
    ) -> tuple[list[str], list[CrawlFailure]]:
        """Internal: the errors and failures an execution starts with.

        A plan made by hand may have only one of the two. Its other half is
        derived, so that neither view of the result looks clean.
        """
        errors = list(read_errors(self))
        failures = list(self.failures)
        if errors and not failures:
            failures = [
                CrawlFailure(
                    stage="expand",
                    ref=None,
                    parent_ref=None,
                    exc_type="LegacyExpansionError",
                    message=error,
                    reason_category="crawler_structural",
                    retryable=False,
                    ts=started_at,
                    branch_isolated=True,
                )
                for error in errors
            ]
        elif failures and not errors:
            errors = [
                f"expander branch '{failure.ref}': {failure.message}"
                for failure in failures
            ]
        return errors, failures


@dataclass(frozen=True)
class RunConfig:
    """Configuration for one single-root runner invocation.

    ``leaf_limit`` caps the number of leaves processed by one root; 0 means
    no limit. ``run_plugin()`` applies the same cap independently to every
    root discovered by its source.
    ``async_concurrency`` bounds the number of concurrent leaf-processing
    slots in ``async_run_crawl()`` and ``execute_plan()`` — each slot covers
    the full ``sink.consume()`` + callback pair, so slow ``on_leaf`` or
    ``on_planned_leaf`` callbacks reduce effective fetch concurrency. Ignored
    by the synchronous runners.

    ``heartbeat_interval_s`` and ``heartbeat_every_leaves`` say how often the
    observer of the run gets a :class:`~ladon.run.ProgressEvent`: after the
    first leaf that ends when so many seconds have passed, or so many leaves
    have ended, since the last one or the start of the run. ``None`` turns
    either off. There is no timer, so nothing is sent while a leaf runs.
    """

    leaf_limit: int = 0
    async_concurrency: int = 10
    heartbeat_interval_s: float | None = 30.0
    heartbeat_every_leaves: int | None = 100

    def __post_init__(self) -> None:
        if self.async_concurrency < 1:
            raise ValueError(
                f"async_concurrency must be >= 1, got {self.async_concurrency}"
            )
        for name in ("heartbeat_interval_s", "heartbeat_every_leaves"):
            value = getattr(self, name)
            # Not ``value <= 0``, which is false for NaN.
            if value is not None and not value > 0:
                raise ValueError(
                    f"{name} must be positive or None, got {value}"
                )


@dataclass(frozen=True)
class RunResult:
    """Outcome of a crawl run — returned by run_crawl(), execute_plan_sync(), and execute_plan().

    ``record`` is the first expander's record. It is ``None`` if a
    :class:`~ladon.run.CancellationToken` stopped the run before there was one.
    A stopped run returns normally: check ``run_record.status``.

    ``leaves_consumed`` counts leaves for which ``sink.consume()`` returned,
    regardless of whether the record was quarantined or the applicable
    ``on_leaf`` or ``on_planned_leaf`` callback failed.

    ``committed`` counts leaves for which the full pipeline succeeded:
    ``sink.consume()`` returned a record *and* the applicable callback
    completed without raising, or there is no callback.

    ``leaves_failed`` counts leaves for which ``sink.consume()`` failed.
    Callback failures and rejected leaves are not included.

    ``run_record`` is the :class:`~ladon.run.RunSnapshot` of the run, with the
    status and every leaf outcome. In a plugin run all results share the
    record of the whole run, so ``run_record.committed`` may be larger than
    ``committed``, which covers one root. It is ignored by ``==`` and
    ``hash()``.

    ``leaves_persisted`` is the deprecated name of ``committed``.

    ``failures`` holds one :class:`~ladon.run.CrawlFailure` per skipped
    expander branch (Phase 1), then one per failed leaf consume or callback
    (Phase 3) in source order. A result with ``leaves_failed == 0`` may still
    contain branch or callback failures — always inspect ``failures`` for a
    complete picture of what went wrong. A fatal exception propagates instead
    of being recorded here.

    ``errors`` has the same failures as strings, in the formats
    ``"expander branch '...': ..."``, ``"ref[N] consume failed: ..."`` and
    ``"ref[N] callback failed: ..."``. Reading it is deprecated.
    """

    record: object | None
    leaves_consumed: int
    committed: int
    leaves_failed: int
    errors: tuple[str, ...]
    # Keyword-only, so that subclasses can still add required fields.
    failures: tuple[CrawlFailure, ...] = field(default=(), kw_only=True)
    # Not compared: runs with the same outcome must compare equal.
    run_record: RunSnapshot = field(compare=False, kw_only=True)

    @property
    def leaves_persisted(self) -> int:
        """Deprecated: read ``committed`` instead."""
        _warn_leaves_persisted()
        return self.committed


@dataclass(frozen=True)
class PluginRunResult:
    """Aggregate outcome of running every top-level ref from a plugin Source.

    ``roots`` has one :class:`~ladon.run.RootOutcome` for every discovered
    root, in source order. It is empty when discovery failed.

    ``top_refs`` and ``results`` have the same order and length: result ``i``
    is the outcome for ``top_refs[i]``. A root stopped by
    ``ExpansionNotReadyError``, or by a :class:`~ladon.run.CancellationToken`
    before it was expanded, is in neither, only in ``roots`` and
    ``run_record``. So is a root that was not started. Failures are on each
    result, in ``RunResult.failures``.
    ``errors`` flattens the per-root error strings with their index in
    ``roots``, or holds ``"discovery failed: ..."``. Reading it is deprecated.

    ``leaves_consumed``, ``committed`` and ``leaves_failed`` are sums over
    ``results``. ``run_record`` covers all roots and says how the run ended.
    It is ignored by ``==`` and ``hash()``. ``leaves_persisted`` is the
    deprecated name of ``committed``.

    ``RunConfig.leaf_limit`` applies independently to each top-level run,
    because :func:`run_plugin` processes each discovered ref as
    :func:`run_crawl` would. A fatal error for a root propagates instead of
    returning a partial aggregate. A discovery failure returns an aggregate
    without roots, described by ``run_record``. Earlier roots may already have
    invoked ``on_leaf`` when a later root aborts, so callbacks passed to
    :func:`run_plugin` must be idempotent if the caller retries the plugin.
    """

    top_refs: tuple[object, ...]
    results: tuple[RunResult, ...]
    leaves_consumed: int
    committed: int
    leaves_failed: int
    errors: tuple[str, ...]
    # Not compared: runs with the same outcome must compare equal.
    run_record: RunSnapshot = field(compare=False, kw_only=True)
    roots: tuple[RootOutcome, ...] = field(kw_only=True)

    @property
    def leaves_persisted(self) -> int:
        """Deprecated: read ``committed`` instead."""
        _warn_leaves_persisted()
        return self.committed

    @classmethod
    def from_runs(
        cls,
        top_refs: tuple[object, ...],
        results: tuple[RunResult, ...],
        *,
        run_record: RunSnapshot,
        roots: tuple[RootOutcome, ...],
        indices: Sequence[int] | None = None,
    ) -> PluginRunResult:
        """Build a stable aggregate from source-order per-root outcomes.

        ``indices`` gives the index in ``roots`` of each result. Leave it out
        when every root has one.
        """
        if indices is None:
            indices = range(len(results))

        return cls(
            top_refs=top_refs,
            results=results,
            leaves_consumed=sum(result.leaves_consumed for result in results),
            committed=sum(result.committed for result in results),
            leaves_failed=sum(result.leaves_failed for result in results),
            errors=tuple(
                f"discovery failed: {failure.message}"
                for failure in run_record.failures
                if failure.stage == "discover"
            )
            + tuple(
                f"top_ref[{index}]: {error}"
                for index, result in zip(indices, results, strict=True)
                for error in read_errors(result)
            ),
            run_record=run_record,
            roots=roots,
        )


def _deprecate_errors(*classes: type) -> None:
    # After @dataclass has run, which would take the descriptor for a default.
    for cls in classes:
        setattr(cls, "errors", _DeprecatedErrors())  # noqa: B010


_deprecate_errors(CrawlPlan, RunResult, PluginRunResult)


def check_expanders(kind: str, name: str, expanders: Sequence[object]) -> None:
    """Internal: raise ``ValueError`` for a plugin without expanders."""
    if not expanders:
        raise ValueError(f"{kind} '{name}' has no expanders configured")


def discovery_raised(run: RunState, exc: Exception) -> None:
    """Internal: note and log a failed discovery."""
    run.discovery_raised(exc)
    logger.error(
        "discovery failed — error=%s",
        exc,
        extra={
            "plugin": run.name,
            "error": str(exc),
            "error_type": type(exc).__name__,
        },
    )


def discovery_completed(run: RunState) -> None:
    """Internal: tell and log what was found, outside the caller's ``try``.

    An error from the application's logging setup is not a failed discovery.
    """
    run.discovery_completed()
    if run.intentional_empty is not None:
        reason = run.intentional_empty.reason
        logger.info(
            "discovery is intentionally empty — %s",
            reason,
            extra={"plugin": run.name, "reason": reason},
        )
    elif run.unexplained_empty:
        logger.warning(
            "discovery returned no refs and no EmptyDiscovery",
            extra={"plugin": run.name},
        )


def run_cancelled(run: RunState) -> bool:
    """Internal: a checkpoint outside a root. Logs it if the run stops here."""
    cancelled = run.checkpoint()
    if cancelled:
        logger.info("run cancelled", extra={"plugin": run.name})
    return cancelled


def build_plan(root: RootState, leaves: list[Leaf]) -> Any:
    """Internal: return the ``CrawlPlan`` of a finished expansion.

    ``Any``, because this is where the deliberately erased chain interior
    meets the sink's leaf type.
    """
    return CrawlPlan(
        record=root.record,
        leaves=tuple(leaf.ref for leaf in leaves),
        errors=tuple(root.branch_errors),
        failures=tuple(root.failures),
        top_ref=root.ref,
        expanded=root.expanded,
    )


def bind_plan(run: RunState, context: RunContext, plan: Any) -> Any:
    """Internal: give a plan the run that planned it.

    If the token stopped planning, the run ends here and the plan is used up.
    """
    lifecycle = PlanLifecycle(context, run)
    record = None
    if run.is_stopped_by_token:
        record = lifecycle.claim().finish()
    return replace(
        plan, context=context, run_record=record, _lifecycle=lifecycle
    )


def start_planned_root(run: RunState, plan: CrawlPlan[Any]) -> RootState | None:
    """Internal: return the root of a run that executes ``plan``.

    ``None`` if the token stops the run before.
    """
    # Planning with a context started the root already. Only the leaves come
    # from the plan then.
    if run.roots:
        (root,) = run.roots
        return root
    run.begin()
    if run_cancelled(run):
        return None
    root = run.start_root(
        plan.top_ref, record=plan.record, expanded=plan.expanded
    )
    root.carry_forward(*plan.carried_forward(run.started_at))
    return root


def run_crawl(
    top_ref: object,
    plugin: CrawlPlugin[Any, Any, LeafRecordT],
    client: SyncHttpClientProtocol,
    config: RunConfig,
    on_leaf: OnLeafCallback[LeafRecordT, object] | None = None,
    *,
    context: RunContext | None = None,
) -> RunResult:
    """Run a single top-level ref through the plugin adapter stack.

    Args:
        top_ref:  Reference to the resource to expand.
        plugin:   Crawl plugin providing source, expanders, and sink.
        client:   Configured synchronous HTTP client protocol implementation.
        config:   Run-level configuration (limits, flags).
        on_leaf:  Optional callback invoked after each successful leaf
                  consume. Use this hook for DB writes, serialization,
                  etc. Receives (leaf_record, parent_record).
        context:  Optional run identity; without a ``run_id``, one is
                  generated. Readable inside the run through
                  :func:`~ladon.run.current_run`.

    Returns:
        RunResult with counts and any branch or leaf failures. Also when a
        :class:`~ladon.run.CancellationToken` stopped the run: check
        ``run_record.status``. ``record`` is ``None`` if it stopped before the
        first expander.

    Every exception below except ``ValueError`` carries the run's
    :class:`~ladon.run.RunSnapshot` in its ``run_record`` attribute, unless
    the exception does not allow new attributes.

    Raises:
        ExpansionNotReadyError:     Raised from any expander or the Sink. The
                                    ref (or an intermediate ref) is not ready;
                                    leaves that were not started are skipped.
                                    Caller should record the event and
                                    move on; retry on the next scheduled run.
        PartialExpansionError:      Raised from the first expander or Sink.
                                    From non-first expanders the failing
                                    branch is isolated and recorded in
                                    RunResult.failures instead.
        ChildListUnavailableError:  Raised from the first expander or Sink.
                                    Same isolation rule applies to non-first
                                    expanders as for PartialExpansionError.
        AssetDownloadError:         Raised from the Sink or an Expander. This
                                    explicitly fatal plugin error propagates.
        BaseException:              KeyboardInterrupt and other fatal errors
                                    propagate unchanged.
        ValueError:                 Plugin has no expanders configured.
    """
    check_expanders("CrawlPlugin", plugin.name, plugin.expanders)
    identity = make_identity(context)
    with (
        bind_run(identity),
        RunState(plugin, identity, context, top_ref=top_ref) as run,
    ):
        run.begin()
        if not run_cancelled(run):
            root = run.start_root(top_ref)
            _run_root(run, root, plugin, client, config, on_leaf)
        return run.result()


def _run_root(
    run: RunState,
    root: RootState,
    plugin: CrawlPlugin[Any, Any, LeafRecordT],
    client: SyncHttpClientProtocol,
    config: RunConfig,
    on_leaf: OnLeafCallback[LeafRecordT, object] | None,
) -> None:
    """Expand one root and process its leaves.

    Raises what stops the run. Not-ready is only noted in ``root``.
    """
    logger.info(
        "run_crawl started",
        extra={"plugin": plugin.name, "ref": str(root.ref)},
    )
    if not root.checkpoint():
        leaves = _expand(root, plugin, client)
        if root.not_ready is None and not root.checkpoint():
            _run_leaves(
                run,
                root,
                root.select(leaves, config),
                plugin,
                client,
                on_leaf,
                planned=False,
            )
    log_root_end(logger, "run_crawl", plugin.name, root)


def _expand(
    root: RootState,
    plugin: CrawlPlugin[Any, Any, Any],
    client: SyncHttpClientProtocol,
) -> list[Leaf]:
    """Phase 1: traverse all expanders in order and return the leaves.

    The first expander handles the root's ref and yields the top-level record.
    Each other expander gets the refs produced by the previous one. There,
    ``PartialExpansionError`` and ``ChildListUnavailableError`` only skip a
    branch. Not-ready is noted in ``root`` and gives no leaves.
    """
    ref, parent_ref = root.ref, None
    try:
        expansion = plugin.expanders[0].expand(ref, client)
        root.record = expansion.record
        nodes = [
            Leaf(child, ref, expansion.record) for child in expansion.child_refs
        ]
        for expander in plugin.expanders[1:]:
            next_nodes: list[Leaf] = []
            for node in nodes:
                ref, parent_ref = node.ref, node.parent_ref
                try:
                    expansion = expander.expand(ref, client)
                except ExpansionNotReadyError:
                    raise
                except (
                    PartialExpansionError,
                    ChildListUnavailableError,
                ) as exc:
                    root.branch_failed(node, exc)
                    log_branch_failure(logger, plugin.name, ref, exc)
                    continue
                next_nodes.extend(
                    Leaf(child, ref, expansion.record)
                    for child in expansion.child_refs
                )
            nodes = next_nodes
    except Exception as exc:
        root.expansion_raised(ref, parent_ref, exc)
        if root.not_ready is None:
            raise
        return []
    root.expanded = len(nodes)
    return nodes


def _run_leaves(
    run: RunState,
    root: RootState,
    leaves: list[Leaf],
    plugin: CrawlPlugin[Any, Any, Any],
    client: SyncHttpClientProtocol,
    callback: Callable[[Any, Any], None] | None,
    *,
    planned: bool,
    on_progress: Callable[[int, int], None] | None = None,
) -> None:
    """Phase 3: pass each leaf to the sink and its record to the callback."""
    phase = LeafPhase(
        run,
        root,
        logger,
        len(leaves),
        planned=planned,
        on_progress=on_progress,
    )
    for index, leaf in enumerate(leaves):
        if root.closed or root.checkpoint():
            break
        with phase.admit(index) as work:
            with work.stage("consume"):
                work.consumed(plugin.sink.consume(leaf.ref, client))
            if callback is not None and work.outcome == "committed":
                with work.stage("callback"):
                    callback(
                        work.record, leaf.ref if planned else leaf.parent_record
                    )
    run.raise_stop()


def run_plugin(
    plugin: CrawlPlugin[Any, Any, LeafRecordT],
    client: SyncHttpClientProtocol,
    config: RunConfig,
    on_leaf: OnLeafCallback[LeafRecordT, object] | None = None,
    *,
    context: RunContext | None = None,
) -> PluginRunResult:
    """Discover and run every top-level ref exposed by a sync plugin.

    This is the whole-plugin counterpart to :func:`run_crawl`. It calls
    ``plugin.source.discover(client)`` exactly once, then processes discovered
    refs in source order, each as :func:`run_crawl` would. The whole call is
    one run: discovery and every root share one identity.

    Discovery is the call and the reading of the whole iterable. If either
    raises an ``Exception``, no root is run: the refs read so far are dropped
    and the result's ``run_record`` has status ``discovery_failed`` and one
    failure with ``stage="discover"``. Zero refs give ``discovery_empty``,
    unless ``discover()`` returned :class:`~ladon.run.EmptyDiscovery`. A
    :class:`~ladon.run.CancellationToken` can stop the run before or after
    discovery; the status is then ``cancelled``.

    ``ExpansionNotReadyError`` stops only the root that raised it. That root
    is in the result's ``roots`` but not in ``results``.

    Processing roots sequentially deliberately avoids introducing a second,
    undocumented concurrency layer. Use :func:`async_run_plugin` for async
    adapters; it preserves this root ordering while each root's leaves retain
    the configured ``async_concurrency``.

    Args:
        plugin:  Crawl plugin providing a source, expanders, and sink.
        client:  Configured synchronous HTTP client protocol implementation.
        config:  Run configuration forwarded to each discovered root.
        on_leaf: Optional callback invoked as in :func:`run_crawl`, for the
            leaves of every root.
        context: Optional run identity; without a ``run_id``, one is
            generated. Readable inside the run through
            :func:`~ladon.run.current_run`.

    Returns:
        A PluginRunResult containing source-order per-root outcomes, totals and
        the ``run_record``. Also when a :class:`~ladon.run.CancellationToken`
        stopped the run: check ``run_record.status``.

    Raises:
        PartialExpansionError: Raised from the first expander or the Sink
            for any root. Fatal errors are never converted into a partial
            aggregate: later roots are not run, and the exception carries the
            run record in its ``run_record`` attribute. Roots completed
            before may already have invoked ``on_leaf``; callbacks must
            therefore be idempotent when the caller retries the whole plugin.
        ChildListUnavailableError: As for ``PartialExpansionError``.
        AssetDownloadError: A Sink or Expander raised this explicitly fatal
            plugin error while processing a discovered root.
        Exception: Any other exception from an expander propagates too.
        BaseException: KeyboardInterrupt and other fatal errors from discovery
            or a root propagate unchanged, with the run record.
        ValueError: Plugin has no expanders configured; discovery is not run.
    """

    check_expanders("CrawlPlugin", plugin.name, plugin.expanders)
    identity = make_identity(context)
    with (
        bind_run(identity),
        RunState(plugin, identity, context) as run,
    ):
        run.begin()
        if run_cancelled(run):
            return run.plugin_result()
        try:
            run.read(plugin.source.discover(client))
        except Exception as exc:
            discovery_raised(run, exc)
        else:
            discovery_completed(run)
        if run_cancelled(run):
            return run.plugin_result()
        for top_ref in run.known_roots:
            if run_cancelled(run):
                break
            root = run.start_root(top_ref)
            _run_root(run, root, plugin, client, config, on_leaf)
            run.finish_root()
        return run.plugin_result()


def plan_crawl_sync(
    top_ref: object,
    plugin: CrawlPlugin[Any, LeafRefT, Any],
    client: SyncHttpClientProtocol,
    *,
    context: RunContext | None = None,
) -> CrawlPlan[LeafRefT]:
    """Run Phase 1 (tree traversal) synchronously and return a CrawlPlan.

    Traverses all expanders in order and collects every leaf ref.  Does not
    call the sink.  Branch failures are recorded in ``CrawlPlan.failures``.

    Note: unlike ``run_crawl``, this function does not accept a ``config``
    argument — Phase 1 (tree traversal) has no configurable parameters.

    With ``context``, planning is the first half of a run: its identity is
    current during the traversal, and the returned plan carries it so that
    execution reuses it, a generated ID included. Such a plan runs once, with a
    plugin of the same ``name`` and ``version``; if you do not execute it, end
    its run with :meth:`CrawlPlan.close() <ladon.runner.CrawlPlan.close>`.
    Without ``context`` the plan has no identity, can be executed repeatedly,
    and :func:`~ladon.run.current_run` is left alone.

    If planning with a ``context`` raises, the run ends there and the exception
    carries its record in ``run_record``. Without one, the exception carries no
    record.

    Returns:
        The plan. If a :class:`~ladon.run.CancellationToken` in ``context``
        stopped planning, the plan has no leaves, its ``run_record`` is set and
        it cannot be executed.

    Raises:
        ExpansionNotReadyError:     Any expander raised this; caller should
                                    retry later.
        PartialExpansionError:      Raised only from the first expander.
        ChildListUnavailableError:  Raised only from the first expander.
        ValueError:                 Plugin has no expanders configured.
    """
    check_expanders("CrawlPlugin", plugin.name, plugin.expanders)
    if context is None:
        return _plan(RootState(top_ref), plugin, client)
    identity = make_identity(context)
    with (
        bind_run(identity),
        RunState(plugin, identity, context, top_ref=top_ref) as run,
    ):
        run.begin()
        if run_cancelled(run):
            plan = build_plan(RootState(top_ref), [])
        else:
            plan = _plan(run.start_root(top_ref), plugin, client)
        return bind_plan(run, context, plan)


def _plan(
    root: RootState,
    plugin: CrawlPlugin[Any, LeafRefT, Any],
    client: SyncHttpClientProtocol,
) -> CrawlPlan[LeafRefT]:
    """Body of ``plan_crawl_sync``, run under the caller's binding."""
    logger.info(
        "plan_crawl_sync started",
        extra={"plugin": plugin.name, "ref": str(root.ref)},
    )
    leaves: list[Leaf] = []
    cancelled = root.checkpoint()
    if not cancelled:
        leaves = _expand(root, plugin, client)
        if root.not_ready is not None:
            raise root.not_ready
        root.planned()
        cancelled = root.checkpoint()
    if cancelled:
        logger.info("plan_crawl_sync cancelled", extra={"plugin": plugin.name})
        return build_plan(root, [])
    logger.info(
        "plan_crawl_sync finished",
        extra={"plugin": plugin.name, "leaf_count": len(leaves)},
    )
    return build_plan(root, leaves)


def execute_plan_sync(
    plan: CrawlPlan[PlannedLeafRefT],
    plugin: CrawlPlugin[Any, PlannedLeafRefT, LeafRecordT],
    client: SyncHttpClientProtocol,
    config: RunConfig,
    on_planned_leaf: (
        OnPlannedLeafCallback[LeafRecordT, PlannedLeafRefT] | None
    ) = None,
    on_progress: Callable[[int, int], None] | None = None,
    *,
    context: RunContext | None = None,
) -> RunResult:
    """Run Phase 3 (leaf fetching) against an existing CrawlPlan.

    Args:
        plan:        Plan produced by ``plan_crawl_sync()``. One made with a
                     context can be executed only once.
        plugin:      Crawl plugin whose sink consumes each leaf.
        client:      Configured synchronous HTTP client protocol implementation.
        config:      Run-level configuration (leaf_limit; async_concurrency ignored).
                     If the plan was already narrowed with ``CrawlPlan.limited_to()``,
                     both caps apply independently — the tighter of the two wins.
        on_planned_leaf: Optional callback receiving
                     ``(leaf_record, leaf_ref)`` after each successful consume.
                     The second argument is the **leaf ref**, not a parent
                     record; ADR-015's typing catches this in one direction — an
                     ``on_planned_leaf``-shaped callback used as ``on_leaf`` is a Pyright
                     error, the reverse is not.
        on_progress: Optional callback receiving ``(leaves_done, total_leaves)``
                     after each leaf attempt, whatever its outcome; skipped
                     leaves are not attempted.  Ordinary
                     ``Exception`` subclasses raised by this callback are logged
                     and swallowed.  A ``BaseException`` propagates instead,
                     pre-empting a pending fatal plugin exception under the
                     severity-tier convention while preserving it in
                     ``__context__``.
        context:     Optional run identity for a plan made without one; without
                     a ``run_id``, one is generated. A plan made with a context
                     runs under its own identity: omit this or pass the
                     identical object.

    Returns:
        RunResult with counts and any branch or leaf failures.  Phase 1
        failures from the plan are carried forward into
        ``RunResult.failures``. Also when a
        :class:`~ladon.run.CancellationToken` stopped the run: check
        ``run_record.status``. If it stopped before the root started, the
        failures are only in the plan.

    Raises:
        ExpansionNotReadyError: Raised from the Sink. The remaining leaves
                            are skipped. This and the exceptions below, except
                            ``ValueError``, carry the run record in
                            ``run_record``.
        PartialExpansionError: Raised from the Sink and propagates.
        ChildListUnavailableError: Raised from the Sink and propagates.
        AssetDownloadError: Raised from the Sink. This explicitly fatal
                            plugin error propagates.
        BaseException:      KeyboardInterrupt and other fatal errors raised by
                            the Sink or ``on_planned_leaf`` propagate unchanged.
        PlanAlreadyExecutedError: The plan was made with a context, and it or
                            a plan that shares its run was executed or closed
                            before. An execution that raised counts too.
        ValueError:         ``context`` is not the object the plan was made
                            with, ``plan.context`` was changed after
                            planning, ``plan.failures`` holds anything but
                            isolated expansion failures, or the plan was made
                            with a context by a plugin with another ``name`` or
                            ``version``. Raised before any leaf is processed;
                            the plan can still be executed.
                            Also raised outside the process that
                            planned with a context.
    """
    identity = plan.check_executable(plugin, context)
    with (
        bind_run(identity),
        plan.claim_run(plugin, identity, context) as run,
    ):
        root = start_planned_root(run, plan)
        if root is None:
            return run.result(plan.record)
        leaves = root.select(map(Leaf, plan.leaves), config)
        logger.info(
            "execute_plan_sync started",
            extra={"plugin": plugin.name, "leaf_count": len(leaves)},
        )
        _run_leaves(
            run,
            root,
            leaves,
            plugin,
            client,
            on_planned_leaf,
            planned=True,
            on_progress=on_progress,
        )
        log_root_end(logger, "execute_plan_sync", plugin.name, root)
        return run.result()
