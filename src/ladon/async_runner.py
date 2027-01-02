"""Ladon async crawl runner — asyncio-based orchestrator.

Mirrors the behaviour of ``runner.run_crawl()`` but drives the crawl with
asyncio:
  1. Phase 1 — expanders are awaited sequentially (fan-out is small).
  2. Phase 3 — sink calls are issued concurrently behind an
     ``asyncio.Semaphore(config.async_concurrency)`` to bound the number of
     in-flight requests.

The plan/execute split (v0.3):
  ``plan_crawl`` runs Phase 1 only and returns a ``CrawlPlan``.
  ``execute_plan`` runs Phase 3 against an existing plan.
  ``async_run_crawl`` remains a self-contained Phase 1+3 entry point with the
  original ``on_leaf(leaf_record, parent_record)`` contract.
  ``execute_plan``'s ``on_planned_leaf`` receives
  ``(leaf_record, leaf_ref)`` per ADR-016 and ADR-015 — different from
  ``async_run_crawl``'s contract.

``ExpansionNotReadyError`` stops its root, as in the sync runner.

Leaf workers stop on two conditions, both kept in the ``RootState``. A fatal
plugin error or an interruption stops the run; ``ExpansionNotReadyError`` stops
the root. A worker notes either, and sends the events of its leaf, before it
releases its semaphore slot. A queued worker checks for both once it has a
slot, so no further leaf reaches the sink. Leaves already admitted finish first;
then the interruption, the first fatal error or the first not-ready error is
raised, in this order. If neither condition holds, the worker looks at the
``CancellationToken``, which closes admission too but raises nothing.

``asyncio.gather(return_exceptions=True)`` is used deliberately: without it,
cancelling the run would not wait for the admitted leaves.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from typing_extensions import TypeVar

from ladon._accounting import (
    Leaf,
    RootState,
    RunState,
)
from ladon.networking.protocols import AsyncHttpClientProtocol
from ladon.plugins.async_protocol import AsyncCrawlPlugin
from ladon.plugins.errors import (
    ChildListUnavailableError,
    ExpansionNotReadyError,
    PartialExpansionError,
)
from ladon.run import (
    RunContext,
    bind_run,
    is_async_callable,
    make_identity,
    run_id_filter,
)
from ladon.runner import (
    CrawlPlan,
    LeafPhase,
    PluginRunResult,
    RunConfig,
    RunResult,
    bind_plan,
    build_plan,
    check_expanders,
    discovery_completed,
    discovery_raised,
    log_branch_failure,
    log_root_end,
    run_cancelled,
    start_planned_root,
)

AsyncLeafRecordT = TypeVar("AsyncLeafRecordT", default=object)
AsyncParentT = TypeVar("AsyncParentT", default=object)
AsyncPlannedLeafRefT = TypeVar("AsyncPlannedLeafRefT", default=object)
AsyncPlanLeafRefT = TypeVar("AsyncPlanLeafRefT", default=object)

AsyncOnLeafCallback = Callable[
    [AsyncLeafRecordT, AsyncParentT], Awaitable[None]
]
AsyncOnPlannedLeafCallback = Callable[
    [AsyncLeafRecordT, AsyncPlannedLeafRefT], Awaitable[None]
]

logger = logging.getLogger(__name__)
logger.addFilter(run_id_filter)


async def async_run_crawl(
    top_ref: object,
    plugin: AsyncCrawlPlugin[Any, Any, AsyncLeafRecordT],
    client: AsyncHttpClientProtocol,
    config: RunConfig,
    on_leaf: AsyncOnLeafCallback[AsyncLeafRecordT, object] | None = None,
    *,
    context: RunContext | None = None,
) -> RunResult:
    """Run a single top-level ref through an async plugin adapter stack.

    Args:
        top_ref:  Reference to the resource to expand.
        plugin:   Async crawl plugin providing expanders and sink.
        client:   Configured asynchronous HTTP client protocol implementation.
        config:   Run-level configuration (limits, concurrency).
        on_leaf:  Optional async callback invoked after each successful leaf
                  consume. Receives (leaf_record, parent_record).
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
    the exception does not allow new attributes. When several leaves raise,
    a non-``Exception`` such as a cancellation comes first, then the fatal
    error that happened first, then the first ``ExpansionNotReadyError``.

    Raises:
        ExpansionNotReadyError:     Any expander or the Sink raised this. The
                                    ref is not yet ready; retry on the next run.
                                    Queued leaves are skipped.
        PartialExpansionError:      Raised from the first expander or Sink.
        ChildListUnavailableError:  Raised from the first expander or Sink.
        AssetDownloadError:         Raised from the Sink or an Expander. This
                                    explicitly fatal plugin error propagates.
        asyncio.CancelledError:     A leaf consume or ``on_leaf`` callback was
                                    cancelled.
        BaseException:              Other fatal BaseException subclasses raised
                                    by a leaf task propagate unchanged.
        ValueError:                 Plugin has no expanders configured.
    """
    check_expanders("AsyncCrawlPlugin", plugin.name, plugin.expanders)
    identity = make_identity(context)
    with (
        bind_run(identity),
        RunState(plugin, identity, context, top_ref=top_ref) as run,
    ):
        run.begin()
        if not run_cancelled(run):
            root = run.start_root(top_ref)
            await _run_root(run, root, plugin, client, config, on_leaf)
        return run.result()


async def _run_root(
    run: RunState,
    root: RootState,
    plugin: AsyncCrawlPlugin[Any, Any, AsyncLeafRecordT],
    client: AsyncHttpClientProtocol,
    config: RunConfig,
    on_leaf: AsyncOnLeafCallback[AsyncLeafRecordT, object] | None,
) -> None:
    """Expand one root and process its leaves.

    Raises what stops the run. Not-ready is only noted in ``root``.
    """
    logger.info(
        "async_run_crawl started",
        extra={"plugin": plugin.name, "ref": str(root.ref)},
    )
    if not root.checkpoint():
        leaves = await _expand(root, plugin, client)
        if root.not_ready is None and not root.checkpoint():
            await _run_leaves(
                run,
                root,
                root.select(leaves, config),
                plugin,
                client,
                on_leaf,
                planned=False,
                concurrency=config.async_concurrency,
            )
    log_root_end(logger, "async_run_crawl", plugin.name, root)


async def _expand(
    root: RootState,
    plugin: AsyncCrawlPlugin[Any, Any, Any],
    client: AsyncHttpClientProtocol,
) -> list[Leaf]:
    """Phase 1: await all expanders in order and return the leaves.

    Same rules as in the sync runner's ``_expand``.
    """
    ref, parent_ref = root.ref, None
    try:
        expansion = await plugin.expanders[0].expand(ref, client)
        root.record = expansion.record
        nodes = [
            Leaf(child, ref, expansion.record) for child in expansion.child_refs
        ]
        for expander in plugin.expanders[1:]:
            next_nodes: list[Leaf] = []
            for node in nodes:
                ref, parent_ref = node.ref, node.parent_ref
                try:
                    expansion = await expander.expand(ref, client)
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


async def _run_leaves(
    run: RunState,
    root: RootState,
    leaves: list[Leaf],
    plugin: AsyncCrawlPlugin[Any, Any, Any],
    client: AsyncHttpClientProtocol,
    callback: Callable[[Any, Any], Awaitable[None]] | None,
    *,
    planned: bool,
    concurrency: int,
    on_progress: Callable[[int, int], None] | None = None,
) -> None:
    """Phase 3: concurrent sink calls and callbacks, bounded by a semaphore."""
    semaphore = asyncio.Semaphore(concurrency)
    phase = LeafPhase(
        run,
        root,
        logger,
        len(leaves),
        planned=planned,
        on_progress=on_progress,
    )

    async def worker(index: int, leaf: Leaf) -> None:
        async with semaphore:
            # What a worker raises is kept in ``root`` before the slot is free:
            # a Task would replace a CancelledError and let a KeyboardInterrupt
            # crash the event loop.
            try:
                # No await between this and the admission.
                if root.closed or root.checkpoint():
                    return
                with phase.admit(index) as work:
                    with work.stage("consume"):
                        work.consumed(
                            await plugin.sink.consume(leaf.ref, client)
                        )
                    if callback is not None and work.outcome == "committed":
                        with work.stage("callback"):
                            await callback(
                                work.record,
                                leaf.ref if planned else leaf.parent_record,
                            )
            except BaseException as exc:
                root.leaf_escaped(exc)

    for outcome in await asyncio.gather(
        *(worker(index, leaf) for index, leaf in enumerate(leaves)),
        return_exceptions=True,
    ):
        if outcome is not None:
            # A worker cancelled while it was queued.
            root.stopped_by(outcome)
    run.raise_stop()


async def async_run_plugin(
    plugin: AsyncCrawlPlugin[Any, Any, AsyncLeafRecordT],
    client: AsyncHttpClientProtocol,
    config: RunConfig,
    on_leaf: AsyncOnLeafCallback[AsyncLeafRecordT, object] | None = None,
    *,
    context: RunContext | None = None,
) -> PluginRunResult:
    """Discover and run every top-level ref exposed by an async plugin.

    This is the whole-plugin counterpart to :func:`async_run_crawl`. It
    awaits ``plugin.source.discover(client)`` exactly once, then processes
    roots in source order. Each root retains the existing bounded concurrent
    leaf processing from :func:`async_run_crawl`; roots are intentionally not
    run concurrently so the public API has one clear concurrency boundary.

    The whole call is one run: discovery and every root share the identity
    given by ``context``, or a generated one, readable inside the run through
    :func:`~ladon.run.current_run`.

    Discovery is the awaited call and the reading of the whole iterable. If
    either raises an ``Exception``, no root is run: the refs read so far are
    dropped and the result's ``run_record`` has status ``discovery_failed``
    and one failure with ``stage="discover"``. Zero refs give
    ``discovery_empty``, unless ``discover()`` returned
    :class:`~ladon.run.EmptyDiscovery`. A
    :class:`~ladon.run.CancellationToken` can stop the run before or after
    discovery; the status is then ``cancelled``.

    ``ExpansionNotReadyError`` stops only the root that raised it. That root
    is in the result's ``roots`` but not in ``results``.

    Fatal errors propagate unchanged, with the run record in their
    ``run_record`` attribute, rather than being converted into a partial
    aggregate, and no later root is run. Earlier roots may already have invoked
    ``on_leaf`` when a later root aborts, so callbacks must be idempotent if
    the caller retries the plugin.

    Returns:
        A PluginRunResult containing source-order per-root outcomes, totals and
        the ``run_record``. Also when a :class:`~ladon.run.CancellationToken`
        stopped the run: check ``run_record.status``.

    Raises:
        PartialExpansionError: Raised from the first expander or the Sink
            for any root.
        ChildListUnavailableError: Raised from the first expander or the Sink
            for any root.
        AssetDownloadError: A Sink or Expander raised this explicitly fatal
            plugin error while processing a discovered root.
        Exception: Any other exception from an expander propagates too.
        BaseException: Cancellation and other fatal errors from discovery or a
            root propagate unchanged, with the run record.
        ValueError: Plugin has no expanders configured; discovery is not run.
    """

    check_expanders("AsyncCrawlPlugin", plugin.name, plugin.expanders)
    identity = make_identity(context)
    with (
        bind_run(identity),
        RunState(plugin, identity, context) as run,
    ):
        run.begin()
        if run_cancelled(run):
            return run.plugin_result()
        try:
            run.read(await plugin.source.discover(client))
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
            await _run_root(run, root, plugin, client, config, on_leaf)
            run.finish_root()
        return run.plugin_result()


async def plan_crawl(
    top_ref: object,
    plugin: AsyncCrawlPlugin[Any, AsyncPlanLeafRefT, Any],
    client: AsyncHttpClientProtocol,
    *,
    context: RunContext | None = None,
) -> CrawlPlan[AsyncPlanLeafRefT]:
    """Run Phase 1 (tree traversal) asynchronously and return a CrawlPlan.

    Traverses all expanders in order and collects every leaf ref.  Does not
    call the sink.  Branch failures are recorded in ``CrawlPlan.failures``.

    Note: unlike ``async_run_crawl``, this function does not accept a
    ``config`` argument — Phase 1 (tree traversal) has no configurable
    parameters.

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
    check_expanders("AsyncCrawlPlugin", plugin.name, plugin.expanders)
    if context is None:
        return await _plan(RootState(top_ref), plugin, client)
    identity = make_identity(context)
    with (
        bind_run(identity),
        RunState(plugin, identity, context, top_ref=top_ref) as run,
    ):
        run.begin()
        if run_cancelled(run):
            plan = build_plan(RootState(top_ref), [])
        else:
            plan = await _plan(run.start_root(top_ref), plugin, client)
        return bind_plan(run, context, plan)


async def _plan(
    root: RootState,
    plugin: AsyncCrawlPlugin[Any, AsyncPlanLeafRefT, Any],
    client: AsyncHttpClientProtocol,
) -> CrawlPlan[AsyncPlanLeafRefT]:
    """Body of ``plan_crawl``, run under the caller's binding."""
    logger.info(
        "plan_crawl started",
        extra={"plugin": plugin.name, "ref": str(root.ref)},
    )
    leaves: list[Leaf] = []
    cancelled = root.checkpoint()
    if not cancelled:
        leaves = await _expand(root, plugin, client)
        if root.not_ready is not None:
            raise root.not_ready
        root.planned()
        cancelled = root.checkpoint()
    if cancelled:
        logger.info("plan_crawl cancelled", extra={"plugin": plugin.name})
        return build_plan(root, [])
    logger.info(
        "plan_crawl finished",
        extra={"plugin": plugin.name, "leaf_count": len(leaves)},
    )
    return build_plan(root, leaves)


async def execute_plan(
    plan: CrawlPlan[AsyncPlannedLeafRefT],
    plugin: AsyncCrawlPlugin[Any, AsyncPlannedLeafRefT, AsyncLeafRecordT],
    client: AsyncHttpClientProtocol,
    config: RunConfig,
    on_planned_leaf: (
        AsyncOnPlannedLeafCallback[AsyncLeafRecordT, AsyncPlannedLeafRefT]
        | None
    ) = None,
    on_progress: Callable[[int, int], None] | None = None,
    *,
    context: RunContext | None = None,
) -> RunResult:
    """Run Phase 3 (leaf fetching) asynchronously against an existing CrawlPlan.

    Args:
        plan:        Plan produced by ``plan_crawl()``. One made with a
                     context can be executed only once.
        plugin:      Async crawl plugin whose sink consumes each leaf.
        client:      Configured asynchronous HTTP client protocol implementation.
        config:      Run-level configuration (leaf_limit, async_concurrency).
                     If the plan was already narrowed with ``CrawlPlan.limited_to()``,
                     both that cap and ``config.leaf_limit`` apply independently —
                     the tighter of the two wins.
        on_planned_leaf: Optional async callback receiving
                     ``(leaf_record, leaf_ref)`` after each successful consume.
                     The second argument is the **leaf ref**, not a parent
                     record; ADR-015's typing catches this in one direction — an
                     ``on_planned_leaf``-shaped callback used as ``on_leaf`` is a Pyright
                     error, the reverse is not.
        on_progress: Optional **synchronous** callback receiving
                     ``(leaves_done, total_leaves)`` after each leaf attempt,
                     whatever its outcome; skipped leaves are not attempted.
                     Called from inside concurrent leaf
                     tasks — order matches completion order, not input order.
                     Async callables are not supported; passing an ``async def``
                     raises ``TypeError`` before leaf processing begins.
                     Ordinary ``Exception`` subclasses raised by this callback
                     are logged and swallowed.  A ``BaseException`` propagates
                     instead, pre-empting a pending fatal plugin exception under
                     the severity-tier convention while preserving it in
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
        ExpansionNotReadyError: Raised from the Sink. Queued leaves are
                                skipped. This and the exceptions below, except
                                ``TypeError`` and ``ValueError``, carry the run
                                record in ``run_record``. The order in which
                                they win is that of :func:`async_run_crawl`.
        PartialExpansionError: Raised from the Sink and propagates.
        ChildListUnavailableError: Raised from the Sink and propagates.
        AssetDownloadError:     Raised from the Sink. This explicitly fatal
                                plugin error propagates.
        TypeError:               ``on_progress`` is an async callable; only
                                synchronous callables are supported.
        asyncio.CancelledError: A leaf consume or ``on_planned_leaf`` callback,
                                or an ``on_progress`` callback, was cancelled.
        BaseException:          Other fatal BaseException subclasses raised
                                by a leaf task propagate unchanged.
        PlanAlreadyExecutedError: The plan was made with a context, and it or
                                a plan that shares its run was executed or
                                closed before. An execution that raised counts
                                too.
        ValueError:             ``context`` is not the object the plan was made
                                with, ``plan.context`` was changed after
                                planning, ``plan.failures`` holds anything
                                but isolated expansion failures, or the plan
                                was made with a context by a plugin with another
                                ``name`` or ``version``. Raised before any leaf
                                is processed; the plan can still be executed.
                                Also raised outside the process that
                                planned with a context.
    """
    identity = plan.check_executable(plugin, context)
    if on_progress is not None and is_async_callable(on_progress):
        raise TypeError(
            "on_progress must be a synchronous callable; async callables "
            "are not supported"
        )
    with (
        bind_run(identity),
        plan.claim_run(plugin, identity, context) as run,
    ):
        root = start_planned_root(run, plan)
        if root is None:
            return run.result(plan.record)
        leaves = root.select(map(Leaf, plan.leaves), config)
        logger.info(
            "execute_plan started",
            extra={"plugin": plugin.name, "leaf_count": len(leaves)},
        )
        await _run_leaves(
            run,
            root,
            leaves,
            plugin,
            client,
            on_planned_leaf,
            planned=True,
            concurrency=config.async_concurrency,
            on_progress=on_progress,
        )
        log_root_end(logger, "execute_plan", plugin.name, root)
        return run.result()
