"""Ladon crawl runner — the core orchestrator.

The runner drives the crawl loop for a single top-level ref:
  1. Traverse plugin.expanders in order, each expanding the refs
     produced by the previous one (multi-level tree traversal).
  2. For each leaf ref produced by the last expander, call
     plugin.sink.consume().
  3. Invoke ``on_leaf`` callback after each successful consume.

Persistence (DB writes, file serialization) is the caller's
responsibility and is injected via the ``on_leaf`` callback. The runner
itself has no DB dependency.

``ExpansionNotReadyError`` is assumed to be a globally premature
condition: when any expander raises it, the run is aborted immediately
and the exception propagates to the caller. The caller must treat it as
"not yet ready" and schedule a retry on the next run — it is never
silently swallowed or converted into a partial result.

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
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Callable, Generic, Protocol, cast

from typing_extensions import TypeVar

from ladon.networking.protocols import SyncHttpClientProtocol
from ladon.plugins.errors import (
    AssetDownloadError,
    ChildListUnavailableError,
    ExpansionNotReadyError,
    LeafUnavailableError,
    PartialExpansionError,
)
from ladon.plugins.protocol import CrawlPlugin
from ladon.run import (
    BoundRun,
    CrawlFailure,
    EmptyDiscovery,
    InputDataError,
    RunContext,
    RunIdentity,
    RunSnapshot,
    RunStatus,
    bind_run,
    make_failure,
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

FATAL_PLUGIN_ERRORS = (
    AssetDownloadError,
    ExpansionNotReadyError,
    PartialExpansionError,
    ChildListUnavailableError,
)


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

    ``context`` is set by planning with ``context=``. Such a plan executes
    under the identity it was planned with. It cannot be set by hand:
    execution rejects a plan whose ``context`` planning did not put there.
    """

    record: object
    leaves: tuple[LeafRefT, ...]
    errors: tuple[str, ...]
    # Keyword-only, so that subclasses can still add required fields.
    failures: tuple[CrawlFailure, ...] = field(default=(), kw_only=True)
    context: RunContext | None = field(default=None, kw_only=True)
    _bound_run: BoundRun | None = field(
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
            _bound_run=self._bound_run,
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
            _bound_run=self._bound_run,
        )

    def identity_for(self, context: RunContext | None) -> RunIdentity:
        """Internal: return the identity to execute this plan under.

        Raises ``ValueError`` if ``context`` conflicts with the plan, or the
        plan's own ``context`` is not the one it was planned with.
        """
        bound = self._bound_run
        # By identity, not equality: two equal contexts without a run ID
        # still describe two different runs.
        if self.context is not (None if bound is None else bound.context):
            raise ValueError(
                "CrawlPlan.context is not the context the plan was made "
                "with; pass context= when planning instead of setting it"
            )
        if bound is None:
            return make_identity(context)
        if context is not None and context is not bound.context:
            raise ValueError(
                "context= differs from the context the plan was made with; "
                "omit it to execute under the plan's own"
            )
        return bound.identity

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
    """

    leaf_limit: int = 0
    async_concurrency: int = 10

    def __post_init__(self) -> None:
        if self.async_concurrency < 1:
            raise ValueError(
                f"async_concurrency must be >= 1, got {self.async_concurrency}"
            )


@dataclass(frozen=True)
class RunResult:
    """Outcome of a crawl run — returned by run_crawl(), execute_plan_sync(), and execute_plan().

    ``leaves_consumed`` counts leaves for which ``sink.consume()`` succeeded,
    regardless of whether the applicable ``on_leaf`` or ``on_planned_leaf``
    callback also succeeded.

    ``leaves_persisted`` counts leaves for which the full pipeline succeeded:
    ``sink.consume()`` completed *and* the applicable callback completed
    without raising. When no callback is supplied, ``leaves_persisted`` equals
    ``leaves_consumed`` (the pipeline trivially succeeds after consume).

    ``leaves_failed`` counts leaves for which ``sink.consume()`` raised a
    non-fatal exception. Callback failures are NOT included here — derive them
    from ``leaves_consumed - leaves_persisted``.

    The following invariant always holds::

        leaves_consumed + leaves_failed == total leaves passed to Phase 3
                                          (after leaf_limit is applied)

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

    record: object
    leaves_consumed: int
    leaves_persisted: int
    leaves_failed: int
    errors: tuple[str, ...]
    # Keyword-only, so that subclasses can still add required fields.
    failures: tuple[CrawlFailure, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class PluginRunResult:
    """Aggregate outcome of running every top-level ref from a plugin Source.

    ``top_refs`` and ``results`` have the same order and length: result ``i``
    is the outcome for discovered ref ``i``. Failures are on each result, in
    ``RunResult.failures``. ``errors`` flattens the per-root error strings with
    their stable source-order index, or holds ``"discovery failed: ..."``.
    Reading it is deprecated.

    ``run_record`` says how the run ended. It is ignored by ``==`` and
    ``hash()``.

    ``RunConfig.leaf_limit`` applies independently to each top-level run,
    because :func:`run_plugin` processes each discovered ref as
    :func:`run_crawl` would. An exception that is globally fatal for a root
    propagates instead of returning a partial aggregate. A discovery failure
    returns an aggregate without roots, described by ``run_record``. Earlier
    roots may already have invoked ``on_leaf`` when a later root aborts, so
    callbacks passed to :func:`run_plugin` must be idempotent if the caller
    retries the plugin.
    """

    top_refs: tuple[object, ...]
    results: tuple[RunResult, ...]
    leaves_consumed: int
    leaves_persisted: int
    leaves_failed: int
    errors: tuple[str, ...]
    # Not compared: runs with the same outcome must compare equal.
    run_record: RunSnapshot = field(compare=False, kw_only=True)

    @classmethod
    def from_runs(
        cls,
        top_refs: tuple[object, ...],
        results: tuple[RunResult, ...],
        *,
        run_record: RunSnapshot,
    ) -> PluginRunResult:
        """Build a stable aggregate from source-order per-root outcomes."""

        return cls(
            top_refs=top_refs,
            results=results,
            leaves_consumed=sum(result.leaves_consumed for result in results),
            leaves_persisted=sum(result.leaves_persisted for result in results),
            leaves_failed=sum(result.leaves_failed for result in results),
            errors=tuple(
                f"discovery failed: {failure.message}"
                for failure in run_record.failures
                if failure.stage == "discover"
            )
            + tuple(
                f"top_ref[{index}]: {error}"
                for index, result in enumerate(results)
                for error in read_errors(result)
            ),
            run_record=run_record,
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


def _run_status(results: Sequence[RunResult]) -> RunStatus:
    """Status of a run whose roots all returned."""
    attempted = sum(r.leaves_consumed + r.leaves_failed for r in results)
    if attempted > 0 and not any(r.leaves_persisted for r in results):
        return RunStatus.FAILED
    if any(r.failures for r in results):
        return RunStatus.PARTIAL
    return RunStatus.DONE


class _Named(Protocol):
    """What a sync and an async plugin share that ``PluginRun`` reads."""

    @property
    def name(self) -> str: ...


class PluginRun:
    """Internal: what a plugin run knows from its start to its record."""

    def __init__(self, plugin: _Named, identity: RunIdentity):
        self.identity = identity
        # First: a plugin's ``name`` and ``version`` may be slow properties.
        self.started_at = datetime.now(UTC)
        self.name = plugin.name
        # Optional metadata: a version that cannot be read must not stop a run.
        try:
            version = getattr(plugin, "version", None)
            self.version = None if version is None else str(version)
        except Exception:
            self.version = None
        self.refs: list[object] = []
        self.intentional_empty: EmptyDiscovery | None = None
        self.unexplained_empty = False
        self.failure: CrawlFailure | None = None

    def read(self, found: Iterable[object] | EmptyDiscovery) -> None:
        """Read what ``discover()`` returned, inside the caller's ``try``."""
        if isinstance(found, EmptyDiscovery):
            self.intentional_empty = found
            return
        # One by one, so that the refs read before an error are counted.
        for ref in found:
            self.refs.append(ref)

    def log_empty(self) -> None:
        """Log an empty discovery, outside the caller's ``try``.

        An error from the application's logging setup is not a failed
        discovery.
        """
        if self.intentional_empty is not None:
            reason = self.intentional_empty.reason
            logger.info(
                "discovery is intentionally empty — %s",
                reason,
                extra={"plugin": self.name, "reason": reason},
            )
        elif not self.refs:
            self.unexplained_empty = True
            logger.warning(
                "discovery returned no refs and no EmptyDiscovery",
                extra={"plugin": self.name},
            )

    def discovery_raised(self, exc: Exception) -> None:
        self.failure = make_failure("discover", exc, ref=None, parent_ref=None)
        logger.error(
            "discovery failed — error=%s",
            exc,
            extra={
                "plugin": self.name,
                "error": str(exc),
                "error_type": type(exc).__name__,
            },
        )

    @property
    def top_refs(self) -> tuple[object, ...]:
        return () if self.failure else tuple(self.refs)

    def finish(self, results: tuple[RunResult, ...]) -> PluginRunResult:
        # Here because of the import cycle.
        from ladon import __version__

        if self.failure is not None:
            status = RunStatus.DISCOVERY_FAILED
            failures: tuple[CrawlFailure, ...] = (self.failure,)
        else:
            status = (
                RunStatus.DISCOVERY_EMPTY
                if self.unexplained_empty
                else _run_status(results)
            )
            failures = tuple(f for r in results for f in r.failures)
        record = RunSnapshot(
            run_id=self.identity.run_id,
            run_id_generated=self.identity.run_id_generated,
            parent_run_id=self.identity.parent_run_id,
            attempt=self.identity.attempt,
            labels=self.identity.labels,
            plugin_name=self.name,
            adapter_version=self.version,
            ladon_version=__version__,
            top_ref=None,
            started_at=self.started_at,
            discovered=len(self.refs),
            roots_started=len(results),
            failures=failures,
            status=status,
            finished_at=datetime.now(UTC),
        )
        return PluginRunResult.from_runs(
            self.top_refs, results, run_record=record
        )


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
        RunResult with counts and any branch or leaf failures.

    Raises:
        ExpansionNotReadyError:     Raised from any expander or the Sink. The
                                    ref (or an intermediate ref) is not ready.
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
    with bind_run(make_identity(context)):
        return _run_crawl(top_ref, plugin, client, config, on_leaf)


def _run_crawl(
    top_ref: object,
    plugin: CrawlPlugin[Any, Any, LeafRecordT],
    client: SyncHttpClientProtocol,
    config: RunConfig,
    on_leaf: OnLeafCallback[LeafRecordT, object] | None,
) -> RunResult:
    """Body of ``run_crawl``, run under the caller's binding."""
    check_expanders("CrawlPlugin", plugin.name, plugin.expanders)

    logger.info(
        "run_crawl started",
        extra={"plugin": plugin.name, "ref": str(top_ref)},
    )

    errors: list[str] = []
    failures: list[CrawlFailure] = []

    # Phase 1 — traverse all expanders in order.
    #
    # The first expander handles top_ref and yields the top-level record
    # (e.g. AuctionRecord) stored in RunResult.record. Remaining expanders
    # chain through the refs produced by the previous level, carrying
    # (child_ref, parent_record, parent_ref) so each leaf knows its direct
    # parent.
    #
    # Single-expander behaviour is identical to the previous implementation.
    #
    # For non-first expanders, exceptions are isolated per branch:
    #   - ExpansionNotReadyError  → re-raised (run is globally premature)
    #   - PartialExpansionError   → branch skipped, error accumulated
    #   - ChildListUnavailableError → branch skipped, error accumulated
    first_expansion = plugin.expanders[0].expand(top_ref, client)
    top_record: object = first_expansion.record
    nodes: list[tuple[object, object, object]] = [
        (child_ref, first_expansion.record, top_ref)
        for child_ref in first_expansion.child_refs
    ]

    for expander in plugin.expanders[1:]:
        next_nodes: list[tuple[object, object, object]] = []
        for ref, _, parent_ref in nodes:
            try:
                expansion = expander.expand(ref, client)
            except ExpansionNotReadyError:
                raise  # run is globally premature — abort
            except (PartialExpansionError, ChildListUnavailableError) as exc:
                errors.append(f"expander branch '{ref}': {exc}")
                failures.append(
                    make_failure(
                        "expand",
                        exc,
                        ref=ref,
                        parent_ref=parent_ref,
                        branch_isolated=True,
                    )
                )
                logger.warning(
                    "expander branch failed",
                    extra={
                        "plugin": plugin.name,
                        "ref": str(ref),
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                )
                continue
            for child_ref in expansion.child_refs:
                next_nodes.append((child_ref, expansion.record, ref))
        nodes = next_nodes

    # Phase 2 — apply leaf limit at the leaf level.
    if config.leaf_limit > 0:
        nodes = nodes[: config.leaf_limit]

    # Phase 3 — sink consumes each leaf ref.
    leaves_consumed = 0
    leaves_persisted = 0
    leaves_failed = 0

    for i, (leaf_ref, parent_record, parent_ref) in enumerate(nodes):
        # Bounded repr: large records (e.g. stories with many comment IDs)
        # can produce kilobyte-long repr strings; truncate for log readability.
        _parent_repr = repr(parent_record)
        if len(_parent_repr) > 120:
            _parent_repr = _parent_repr[:117] + "..."

        try:
            leaf_record = plugin.sink.consume(leaf_ref, client)
        except LeafUnavailableError as exc:
            leaves_failed += 1
            errors.append(f"ref[{i}] consume failed: {exc}")
            failures.append(
                make_failure(
                    "consume", exc, ref=leaf_ref, parent_ref=parent_ref
                )
            )
            logger.warning(
                "leaf unavailable — ref[%d] parent=%s error=%s",
                i,
                _parent_repr,
                exc,
                extra={
                    "plugin": plugin.name,
                    "ref_index": i,
                    "error": str(exc),
                },
            )
            continue
        except FATAL_PLUGIN_ERRORS as exc:
            log_leaf_exception(exc, i, plugin.name)
            raise
        except Exception as exc:
            leaves_failed += 1
            errors.append(f"ref[{i}] consume failed: {exc}")
            failures.append(
                make_failure(
                    "consume", exc, ref=leaf_ref, parent_ref=parent_ref
                )
            )
            log_leaf_exception(exc, i, plugin.name)
            continue
        except BaseException as exc:
            log_leaf_exception(exc, i, plugin.name)
            raise

        leaves_consumed += 1

        if on_leaf is not None:
            try:
                on_leaf(leaf_record, parent_record)
                leaves_persisted += 1
            except Exception as exc:
                errors.append(f"ref[{i}] callback failed: {exc}")
                failures.append(
                    make_failure(
                        "callback", exc, ref=leaf_ref, parent_ref=parent_ref
                    )
                )
                logger.warning(
                    "on_leaf callback failed — ref[%d] parent=%s error=%s",
                    i,
                    _parent_repr,
                    exc,
                    extra={
                        "plugin": plugin.name,
                        "ref_index": i,
                        "error": str(exc),
                    },
                )
            except BaseException as exc:
                log_leaf_exception(exc, i, plugin.name)
                raise
        else:
            leaves_persisted += 1

    logger.info(
        "run_crawl finished",
        extra={
            "plugin": plugin.name,
            "leaves_consumed": leaves_consumed,
            "leaves_persisted": leaves_persisted,
            "leaves_failed": leaves_failed,
        },
    )

    return RunResult(
        record=top_record,
        leaves_consumed=leaves_consumed,
        leaves_persisted=leaves_persisted,
        leaves_failed=leaves_failed,
        errors=tuple(errors),
        failures=tuple(failures),
    )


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
    unless ``discover()`` returned :class:`~ladon.run.EmptyDiscovery`.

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
        the ``run_record``.

    Raises:
        ExpansionNotReadyError: Propagates unchanged from a per-root
            :func:`run_crawl` invocation.
        PartialExpansionError: Propagates unchanged from a per-root
            :func:`run_crawl` invocation.
        ChildListUnavailableError: Propagates unchanged from a per-root
            :func:`run_crawl` invocation. Per that function's own ``Raises:``
            contract, globally fatal expansion errors are never converted into
            a partial aggregate. Roots completed before a later fatal error may
            already have invoked ``on_leaf``; callbacks must therefore be
            idempotent when the caller retries the whole plugin.
        AssetDownloadError: A Sink or Expander raised this explicitly fatal
            plugin error while processing a discovered root.
        Exception: Propagates ordinary exceptions from :func:`run_crawl`.
        BaseException: KeyboardInterrupt and other fatal errors from discovery
            or a per-root :func:`run_crawl` invocation propagate unchanged.
        ValueError: Plugin has no expanders configured; discovery is not run.
    """

    check_expanders("CrawlPlugin", plugin.name, plugin.expanders)
    identity = make_identity(context)
    with bind_run(identity):
        run = PluginRun(plugin, identity)
        try:
            run.read(plugin.source.discover(client))
        except Exception as exc:
            run.discovery_raised(exc)
        else:
            run.log_empty()
        results = tuple(
            _run_crawl(top_ref, plugin, client, config, on_leaf)
            for top_ref in run.top_refs
        )
        return run.finish(results)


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
    execution reuses it, a generated ID included. Without ``context`` the
    plan has no identity and :func:`~ladon.run.current_run` is left alone.

    Raises:
        ExpansionNotReadyError:     Any expander raised this — run is globally
                                    premature; caller should retry later.
        PartialExpansionError:      Raised only from the first expander.
        ChildListUnavailableError:  Raised only from the first expander.
        ValueError:                 Plugin has no expanders configured.
    """
    if context is None:
        return _plan_crawl_sync(top_ref, plugin, client)
    identity = make_identity(context)
    with bind_run(identity):
        plan = _plan_crawl_sync(top_ref, plugin, client)
    return replace(
        plan, context=context, _bound_run=BoundRun(context, identity)
    )


def _plan_crawl_sync(
    top_ref: object,
    plugin: CrawlPlugin[Any, LeafRefT, Any],
    client: SyncHttpClientProtocol,
) -> CrawlPlan[LeafRefT]:
    """Body of ``plan_crawl_sync``, run under the caller's binding."""
    if not plugin.expanders:
        raise ValueError(
            f"CrawlPlugin '{plugin.name}' has no expanders configured"
        )

    logger.info(
        "plan_crawl_sync started",
        extra={"plugin": plugin.name, "ref": str(top_ref)},
    )

    errors: list[str] = []
    failures: list[CrawlFailure] = []

    first_expansion = plugin.expanders[0].expand(top_ref, client)
    top_record: object = first_expansion.record
    # (ref, parent_ref)
    nodes: list[tuple[object, object]] = [
        (child_ref, top_ref) for child_ref in first_expansion.child_refs
    ]

    for expander in plugin.expanders[1:]:
        next_nodes: list[tuple[object, object]] = []
        for ref, parent_ref in nodes:
            try:
                expansion = expander.expand(ref, client)
            except ExpansionNotReadyError:
                raise
            except (PartialExpansionError, ChildListUnavailableError) as exc:
                errors.append(f"expander branch '{ref}': {exc}")
                failures.append(
                    make_failure(
                        "expand",
                        exc,
                        ref=ref,
                        parent_ref=parent_ref,
                        branch_isolated=True,
                    )
                )
                logger.warning(
                    "expander branch failed",
                    extra={
                        "plugin": plugin.name,
                        "ref": str(ref),
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                )
                continue
            next_nodes.extend(
                (child_ref, ref) for child_ref in expansion.child_refs
            )
        nodes = next_nodes

    logger.info(
        "plan_crawl_sync finished",
        extra={"plugin": plugin.name, "leaf_count": len(nodes)},
    )
    # This cast is where the deliberately erased chain interior meets the sink.
    return cast(
        "CrawlPlan[LeafRefT]",
        CrawlPlan(
            record=top_record,
            leaves=tuple(ref for ref, _ in nodes),
            errors=tuple(errors),
            failures=tuple(failures),
        ),
    )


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
        plan:        Plan produced by ``plan_crawl_sync()``.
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
                     after each leaf attempt (success or failure).  Ordinary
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
        ``RunResult.failures``.

    Raises:
        ExpansionNotReadyError: Raised from the Sink and propagates.
        PartialExpansionError: Raised from the Sink and propagates.
        ChildListUnavailableError: Raised from the Sink and propagates.
        AssetDownloadError: Raised from the Sink. This explicitly fatal
                            plugin error propagates.
        BaseException:      KeyboardInterrupt and other fatal errors raised by
                            the Sink or ``on_planned_leaf`` propagate unchanged.
        ValueError:         ``context`` is not the object the plan was made
                            with, ``plan.context`` was changed after
                            planning, or ``plan.failures`` holds anything but
                            isolated expansion failures. Raised before any
                            leaf is processed.
    """
    identity = plan.identity_for(context)
    plan.check_failures()
    with bind_run(identity):
        return _execute_plan_sync(
            plan, plugin, client, config, on_planned_leaf, on_progress
        )


def _execute_plan_sync(
    plan: CrawlPlan[PlannedLeafRefT],
    plugin: CrawlPlugin[Any, PlannedLeafRefT, LeafRecordT],
    client: SyncHttpClientProtocol,
    config: RunConfig,
    on_planned_leaf: OnPlannedLeafCallback[LeafRecordT, PlannedLeafRefT] | None,
    on_progress: Callable[[int, int], None] | None,
) -> RunResult:
    """Body of ``execute_plan_sync``, run under the caller's binding."""
    errors, failures = plan.carried_forward(datetime.now(UTC))
    leaves = plan.leaves
    if config.leaf_limit > 0:
        leaves = leaves[: config.leaf_limit]

    total = len(leaves)

    logger.info(
        "execute_plan_sync started",
        extra={"plugin": plugin.name, "leaf_count": total},
    )

    leaves_consumed = 0
    leaves_persisted = 0
    leaves_failed = 0

    def _fire_progress(done: int, ref_index: int) -> None:
        if on_progress is not None:
            try:
                on_progress(done, total)
            except Exception as _exc:
                logger.warning(
                    "on_progress callback raised — ref[%d]: %s",
                    ref_index,
                    _exc,
                    extra={
                        "plugin": plugin.name,
                        "ref_index": ref_index,
                    },
                )

    for i, leaf_ref in enumerate(leaves):
        try:
            leaf_record = plugin.sink.consume(leaf_ref, client)
        except LeafUnavailableError as exc:
            leaves_failed += 1
            errors.append(f"ref[{i}] consume failed: {exc}")
            failures.append(
                make_failure("consume", exc, ref=leaf_ref, parent_ref=None)
            )
            logger.warning(
                "leaf unavailable — ref[%d] error=%s",
                i,
                exc,
                extra={
                    "plugin": plugin.name,
                    "ref_index": i,
                    "error": str(exc),
                },
            )
            _fire_progress(leaves_consumed + leaves_failed, i)
            continue
        except FATAL_PLUGIN_ERRORS as exc:
            log_leaf_exception(exc, i, plugin.name)
            # Progress includes the current attempt even though it aborts the run.
            _fire_progress(leaves_consumed + leaves_failed + 1, i)
            raise
        except Exception as exc:
            leaves_failed += 1
            errors.append(f"ref[{i}] consume failed: {exc}")
            failures.append(
                make_failure("consume", exc, ref=leaf_ref, parent_ref=None)
            )
            log_leaf_exception(exc, i, plugin.name)
            _fire_progress(leaves_consumed + leaves_failed, i)
            continue
        except BaseException as exc:
            log_leaf_exception(exc, i, plugin.name)
            # Progress includes the current attempt even though it aborts the run.
            _fire_progress(leaves_consumed + leaves_failed + 1, i)
            raise

        leaves_consumed += 1

        if on_planned_leaf is not None:
            try:
                on_planned_leaf(leaf_record, leaf_ref)
                leaves_persisted += 1
            except Exception as exc:
                errors.append(f"ref[{i}] callback failed: {exc}")
                failures.append(
                    make_failure("callback", exc, ref=leaf_ref, parent_ref=None)
                )
                logger.warning(
                    "on_planned_leaf callback failed — ref[%d] error=%s",
                    i,
                    exc,
                    extra={
                        "plugin": plugin.name,
                        "ref_index": i,
                        "error": str(exc),
                    },
                )
            except BaseException as exc:
                # The consume completed, but this leaf's callback attempt is
                # still complete for progress purposes before propagation.
                log_leaf_exception(exc, i, plugin.name)
                _fire_progress(leaves_consumed + leaves_failed, i)
                raise
        else:
            leaves_persisted += 1

        _fire_progress(leaves_consumed + leaves_failed, i)

    logger.info(
        "execute_plan_sync finished",
        extra={
            "plugin": plugin.name,
            "leaves_consumed": leaves_consumed,
            "leaves_persisted": leaves_persisted,
            "leaves_failed": leaves_failed,
        },
    )
    return RunResult(
        record=plan.record,
        leaves_consumed=leaves_consumed,
        leaves_persisted=leaves_persisted,
        leaves_failed=leaves_failed,
        errors=tuple(errors),
        failures=tuple(failures),
    )
