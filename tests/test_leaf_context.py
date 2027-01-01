# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
# pyright: reportUnknownLambdaType=false
"""Contract tests for leaf provenance, ``current_leaf()`` (ADR-017).

The context is recorded from inside the adapter, because that is where it has
to be right.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, dataclass, field, fields
from typing import Any, NamedTuple, cast

import pytest

import ladon
from ladon import (
    AssetDownloadError,
    CrawlPlan,
    Expansion,
    ExpansionNotReadyError,
    LeafContext,
    LeafRejected,
    Quarantined,
    Ref,
    RunConfig,
    RunContext,
    RunIdentity,
    async_run_crawl,
    async_run_plugin,
    current_leaf,
    current_run,
    execute_plan,
    execute_plan_sync,
    plan_crawl,
    plan_crawl_sync,
    run_crawl,
    run_plugin,
)

_CLIENT = cast(Any, None)
_CONFIG = RunConfig()
# One root, two expander levels, two branches. Children by parent URL.
_TREE: Mapping[str, Sequence[str]] = {
    "r0": ("r0/a", "r0/b"),
    "r0/a": ("r0/a/1", "r0/a/2"),
    "r0/b": ("r0/b/1", "r0/b/2"),
    "r1": ("r1/a",),
    "r1/a": ("r1/a/1", "r1/a/2"),
}


class _Seen(NamedTuple):
    stage: str
    url: str
    leaf: LeafContext | None
    run: RunIdentity | None


def _quiet(stage: str, url: str) -> object:
    return None


@dataclass
class _Plugin:
    """Sync plugin that is its own source, expander and sink.

    ``act(stage, url)`` is called in every stage. It may raise, and what it
    returns for a consume replaces the record if it is not ``None``.
    """

    roots: Sequence[str] = ("r0",)
    tree: Mapping[str, Sequence[str]] = field(default_factory=lambda: _TREE)
    act: Callable[[str, str], object] = _quiet
    seen: list[_Seen] = field(default_factory=list[_Seen])
    refs: dict[str, Ref] = field(default_factory=dict[str, Ref])
    name: str = "leaf"
    levels: int = 2

    @property
    def source(self) -> Any:
        return self

    @property
    def expanders(self) -> Any:
        return (self,) * self.levels

    @property
    def sink(self) -> Any:
        return self

    def note(self, stage: str, url: str = "") -> object:
        self.seen.append(_Seen(stage, url, current_leaf(), current_run()))
        return self.act(stage, url)

    def discover(self, client: object) -> Sequence[Ref]:
        self.note("discover")
        return [Ref(url) for url in self.roots]

    def expand(self, ref: Ref, client: object) -> Expansion:
        self.note("expand", ref.url)
        return Expansion(
            record=ref.url,
            child_refs=tuple(Ref(url) for url in self.tree[ref.url]),
        )

    def consume(self, ref: Ref, client: object) -> object:
        self.refs[ref.url] = ref
        replacement = self.note("consume", ref.url)
        return ref.url if replacement is None else replacement

    def callback(self, record: str, other: object) -> None:
        self.note("callback", record)

    def progress(self, done: int, total: int) -> None:
        self.note("progress")

    def leaves(self, stage: str) -> dict[str, LeafContext]:
        """The context seen in ``stage``, by URL."""
        return {
            s.url: s.leaf
            for s in self.seen
            if s.stage == stage and s.leaf is not None
        }

    def outside_leaves(self) -> list[_Seen]:
        return [s for s in self.seen if s.stage not in ("consume", "callback")]


async def _no_wait(stage: str, url: str) -> None:
    pass


@dataclass
class _AsyncPlugin(_Plugin):
    """The same plugin with awaitable methods; ``gate`` can hold a leaf."""

    gate: Callable[[str, str], Awaitable[None]] = _no_wait

    async def discover(self, client: object) -> Sequence[Ref]:  # type: ignore[override]
        return super().discover(client)

    async def expand(self, ref: Ref, client: object) -> Expansion:  # type: ignore[override]
        return super().expand(ref, client)

    async def consume(self, ref: Ref, client: object) -> object:  # type: ignore[override]
        await self.gate("consume", ref.url)
        return super().consume(ref, client)

    async def callback(self, record: str, other: object) -> None:  # type: ignore[override]
        await self.gate("callback", record)
        super().callback(record, other)


def _same(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
    return plan


def _start(
    kind: str,
    plugin: _Plugin,
    *,
    config: RunConfig = _CONFIG,
    derive: Callable[[CrawlPlan[Any]], CrawlPlan[Any]] = _same,
    context: RunContext | None = None,
    top: Ref | None = None,
) -> Any:
    """Call one entry point; a coroutine if the plugin is async.

    ``kind`` is ``crawl``, ``plugin`` or ``plan`` (plan, then execute).
    """
    top = top or Ref(plugin.roots[0])
    callback = cast(Any, plugin.callback)
    if not isinstance(plugin, _AsyncPlugin):
        if kind == "crawl":
            return run_crawl(
                top, plugin, _CLIENT, config, callback, context=context
            )
        if kind == "plugin":
            return run_plugin(
                plugin, _CLIENT, config, callback, context=context
            )
        plan = derive(plan_crawl_sync(top, plugin, _CLIENT))
        return execute_plan_sync(
            plan,
            plugin,
            _CLIENT,
            config,
            callback,
            plugin.progress,
            context=context,
        )

    adapter = cast(Any, plugin)

    async def run() -> object:
        if kind == "crawl":
            return await async_run_crawl(
                top, adapter, _CLIENT, config, callback, context=context
            )
        if kind == "plugin":
            return await async_run_plugin(
                adapter, _CLIENT, config, callback, context=context
            )
        plan = derive(await plan_crawl(top, adapter, _CLIENT))
        return await execute_plan(
            plan,
            adapter,
            _CLIENT,
            config,
            callback,
            plugin.progress,
            context=context,
        )

    return run()


def _run(kind: str, plugin: _Plugin, **kwargs: Any) -> Any:
    result = _start(kind, plugin, **kwargs)
    return asyncio.run(result) if asyncio.iscoroutine(result) else result


both_flavours = pytest.mark.parametrize("flavour", [_Plugin, _AsyncPlugin])
every_kind = pytest.mark.parametrize("kind", ["crawl", "plugin", "plan"])


@every_kind
@both_flavours
def test_sink_and_callback_see_the_leaf(
    flavour: type[_Plugin], kind: str
) -> None:
    roots = ("r0", "r1") if kind == "plugin" else ("r0",)
    plugin = flavour(roots=roots)

    _run(kind, plugin, context=RunContext(run_id="mine"))

    consumed = plugin.leaves("consume")
    handled = plugin.leaves("callback")
    urls = [url for root in roots for a in _TREE[root] for url in _TREE[a]]
    assert list(consumed) == urls
    for url, leaf in consumed.items():
        root = url.split("/")[0]
        assert handled[url] is leaf
        assert leaf.run.run_id == "mine"
        assert leaf.ref is plugin.refs[url]
        parent = None if kind == "plan" else Ref(url.rsplit("/", 1)[0])
        assert leaf.parent_ref == parent
        assert leaf.root_index == roots.index(root)
        assert leaf.leaf_index == [u for u in urls if u[:2] == root].index(url)
        assert leaf.consume_ms is None and leaf.callback_ms is None
    for seen in plugin.seen:
        if seen.leaf is not None:
            assert seen.leaf.run is seen.run
    assert all(seen.leaf is None for seen in plugin.outside_leaves())
    assert current_leaf() is None


@both_flavours
def test_first_level_leaf_has_the_top_ref_as_parent(
    flavour: type[_Plugin],
) -> None:
    top = Ref("r0")
    plugin = flavour(levels=1)

    _run("crawl", plugin, top=top)

    leaves = plugin.leaves("consume")
    assert list(leaves) == ["r0/a", "r0/b"]
    assert all(leaf.parent_ref is top for leaf in leaves.values())


@both_flavours
def test_root_index_counts_a_not_ready_root(flavour: type[_Plugin]) -> None:
    def act(stage: str, url: str) -> None:
        if (stage, url) == ("expand", "r0"):
            raise ExpansionNotReadyError("later")

    plugin = flavour(roots=("r0", "r1"), act=act)

    _run("plugin", plugin)

    leaves = plugin.leaves("consume")
    assert {leaf.root_index for leaf in leaves.values()} == {1}
    assert [leaf.leaf_index for leaf in leaves.values()] == [0, 1]


def test_equal_refs_in_flight_keep_their_own_index() -> None:
    seen: list[tuple[object, str, LeafContext | None, LeafContext | None]] = []

    async def main() -> None:
        arrived = {"consume": 0, "callback": 0}
        both = {stage: asyncio.Event() for stage in arrived}

        async def gate(stage: str, url: str) -> None:
            before = current_leaf()
            arrived[stage] += 1
            if arrived[stage] == 2:
                both[stage].set()
            await both[stage].wait()
            seen.append((asyncio.current_task(), stage, before, current_leaf()))

        plugin = _AsyncPlugin(tree={"r0": ("a",), "a": ("x", "x")}, gate=gate)
        await asyncio.wait_for(_start("crawl", plugin), 5)

    asyncio.run(main())

    indices: list[int] = []
    for task in {task for task, *_ in seen}:
        mine = [entry for entry in seen if entry[0] is task]
        assert [stage for _, stage, *_ in mine] == ["consume", "callback"]
        leaf = mine[0][2]
        assert leaf is not None
        assert all(
            before is leaf and after is leaf for *_, before, after in mine
        )
        indices.append(leaf.leaf_index)
    assert sorted(indices) == [0, 1]


def test_leaves_finishing_in_reverse_order_keep_their_index() -> None:
    urls = ("0", "1", "2")
    stored: dict[int, str] = {}

    async def main() -> None:
        done = {url: asyncio.Event() for url in urls}

        async def gate(stage: str, url: str) -> None:
            if stage == "consume" and url != urls[-1]:
                await done[urls[urls.index(url) + 1]].wait()

        async def store(record: str, other: object) -> None:
            leaf = current_leaf()
            assert leaf is not None
            stored[leaf.leaf_index] = record
            done[record].set()

        plugin = _AsyncPlugin(tree={"r0": ("a",), "a": urls}, gate=gate)
        await asyncio.wait_for(
            async_run_crawl(
                Ref("r0"),
                cast(Any, plugin),
                _CLIENT,
                RunConfig(async_concurrency=3),
                store,
            ),
            5,
        )

    asyncio.run(main())

    assert list(stored.items()) == [(2, "2"), (1, "1"), (0, "0")]


@pytest.mark.parametrize(
    ("plan_limit", "leaf_limit", "expected"),
    [(2, 3, ("1", "3")), (4, 3, ("1", "3", "4"))],
)
@both_flavours
def test_leaf_index_follows_filters_and_limits(
    flavour: type[_Plugin],
    plan_limit: int,
    leaf_limit: int,
    expected: tuple[str, ...],
) -> None:
    def act(stage: str, url: str) -> None:
        if stage == "consume":
            raise RuntimeError(url)

    urls = tuple("012345")
    plugin = flavour(tree={"r0": ("a",), "a": urls}, act=act)

    result = _run(
        "plan",
        plugin,
        config=RunConfig(leaf_limit=leaf_limit),
        derive=lambda plan: plan.excluding(
            lambda ref: ref.url in ("0", "2")
        ).limited_to(plan_limit),
    )

    leaves = plugin.leaves("consume")
    assert {url: leaf.leaf_index for url, leaf in leaves.items()} == {
        url: index for index, url in enumerate(expected)
    }
    assert list(result.errors) == [
        f"ref[{leaf.leaf_index}] consume failed: {url}"
        for url, leaf in leaves.items()
    ]


class _Abort(BaseException):
    pass


@dataclass(frozen=True)
class _Frozen(AssetDownloadError):
    reason: str = "frozen"


_ENDINGS: dict[str, tuple[str, object]] = {
    "committed": ("consume", None),
    "failed": ("consume", RuntimeError("boom")),
    "callback_failed": ("callback", RuntimeError("boom")),
    "rejected": ("consume", LeafRejected("no")),
    "quarantined": ("consume", Quarantined("record", "check")),
    "deferred": ("consume", ExpansionNotReadyError("later")),
    "fatal": ("consume", AssetDownloadError("boom")),
    "frozen": ("consume", _Frozen()),
    "abort_in_sink": ("consume", _Abort()),
    "interrupt_in_sink": ("consume", KeyboardInterrupt()),
    "interrupt_in_callback": ("callback", KeyboardInterrupt()),
}


@pytest.mark.parametrize("ending", list(_ENDINGS))
@every_kind
@both_flavours
def test_leaf_is_unset_after_every_ending(
    flavour: type[_Plugin], kind: str, ending: str
) -> None:
    stage, outcome = _ENDINGS[ending]

    def act(at: str, url: str) -> object:
        if (at, url) != (stage, "r0/a/1"):
            return None
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    roots = ("r0", "r1") if kind == "plugin" else ("r0",)
    plugin = flavour(roots=roots, act=act)
    raised: list[BaseException] = []
    left: list[LeafContext | None] = []

    async def awaited(run: Awaitable[object]) -> None:
        # In the task that runs the runner, where a missing reset would show.
        try:
            await run
        except BaseException as exc:
            raised.append(exc)
        left.append(current_leaf())

    try:
        run = _start(kind, plugin)
    except BaseException as exc:
        raised.append(exc)
    else:
        if asyncio.iscoroutine(run):
            asyncio.run(awaited(run))
    left.append(current_leaf())

    assert all(leaf is None for leaf in left)
    assert plugin.leaves("consume")
    # on_progress and the later roots' expanders run after a leaf has ended.
    assert all(seen.leaf is None for seen in plugin.outside_leaves())
    if kind == "plan":
        assert any(seen.stage == "progress" for seen in plugin.seen)
    stops_run = ending in ("fatal", "frozen") or ending.startswith(
        ("abort", "interrupt")
    )
    # A plugin run goes on with the next root after a deferred leaf.
    if stops_run or (ending == "deferred" and kind != "plugin"):
        assert len(raised) == 1 and raised[0] is outcome
    else:
        assert raised == []


@pytest.mark.parametrize("stage", ["consume", "callback"])
def test_external_cancellation_unsets_the_leaf(stage: str) -> None:
    async def main() -> None:
        held = asyncio.Event()

        async def gate(at: str, url: str) -> None:
            if at == stage:
                held.set()
                await asyncio.Event().wait()

        plugin = _AsyncPlugin(gate=gate)
        progress: list[LeafContext | None] = []

        async def run() -> None:
            plan = await plan_crawl(Ref("r0"), cast(Any, plugin), _CLIENT)
            with pytest.raises(asyncio.CancelledError):
                await execute_plan(
                    plan,
                    cast(Any, plugin),
                    _CLIENT,
                    _CONFIG,
                    cast(Any, plugin.callback),
                    lambda done, total: progress.append(current_leaf()),
                )
            assert current_leaf() is None

        task = asyncio.create_task(run())
        await asyncio.wait_for(held.wait(), 5)
        task.cancel()
        await task
        assert progress and all(leaf is None for leaf in progress)

    asyncio.run(main())


@pytest.mark.parametrize(
    ("inner_kind", "error"),
    [
        (kind, error)
        for kind in ("crawl", "plugin", "plan")
        for error in (None, "consume", "expand")
        # Executing a plan runs no expander.
        if (kind, error) != ("plan", "expand")
    ],
)
@both_flavours
def test_nested_run_hides_the_outer_leaf(
    flavour: type[_Plugin], inner_kind: str, error: str | None
) -> None:
    def act(stage: str, url: str) -> None:
        if stage == error:
            raise (AssetDownloadError if error == "consume" else ValueError)()

    inner = flavour(act=_quiet if error is None else act)
    checks: list[bool] = []

    # Made outside any leaf: planning alone would keep the outer one.
    plan = (
        plan_crawl_sync(Ref("r0"), _Plugin(), _CLIENT)
        if inner_kind == "plan"
        else None
    )

    def before_inner() -> LeafContext:
        leaf = current_leaf()
        assert leaf is not None
        return leaf

    def after_inner(leaf: LeafContext) -> None:
        checks.append(current_leaf() is leaf and current_run() is leaf.run)

    config = RunConfig(leaf_limit=1)
    context = RunContext(run_id="inner")

    if flavour is _Plugin:

        def callback(record: str, other: object) -> None:
            leaf = before_inner()
            try:
                if plan is None:
                    _run(inner_kind, inner, context=context)
                else:
                    execute_plan_sync(
                        plan, inner, _CLIENT, _CONFIG, context=context
                    )
            except (AssetDownloadError, ValueError):
                pass
            after_inner(leaf)

        outer = _Plugin()
        outer.callback = callback  # type: ignore[method-assign]
        _run("crawl", outer, config=config)
    else:

        async def async_callback(record: str, other: object) -> None:
            leaf = before_inner()
            try:
                if plan is None:
                    await _start(inner_kind, inner, context=context)
                else:
                    await execute_plan(
                        plan,
                        cast(Any, inner),
                        _CLIENT,
                        _CONFIG,
                        context=context,
                    )
            except (AssetDownloadError, ValueError):
                pass
            after_inner(leaf)

        async_outer = _AsyncPlugin()
        async_outer.callback = async_callback  # type: ignore[method-assign]
        _run("crawl", async_outer, config=config)

    assert checks == [True]
    assert inner.seen
    for seen in inner.seen:
        assert seen.run is not None and seen.run.run_id == "inner"
        if seen.stage in ("consume", "callback"):
            assert seen.leaf is not None and seen.leaf.run is seen.run
        else:
            assert seen.leaf is None


@pytest.mark.parametrize(
    "context",
    [None, RunContext(run_id="inner")],
    ids=["without_context", "with_context"],
)
@both_flavours
def test_only_planning_with_context_hides_the_outer_leaf(
    flavour: type[_Plugin], context: RunContext | None
) -> None:
    inner = flavour()
    outer = flavour()
    outer_leaves: list[LeafContext | None] = []
    if isinstance(outer, _AsyncPlugin):

        async def async_callback(record: str, other: object) -> None:
            outer_leaves.append(current_leaf())
            await plan_crawl(
                Ref("r0"), cast(Any, inner), _CLIENT, context=context
            )
            outer_leaves.append(current_leaf())

        outer.callback = async_callback  # type: ignore[method-assign]
    else:

        def callback(record: str, other: object) -> None:
            outer_leaves.append(current_leaf())
            plan_crawl_sync(Ref("r0"), inner, _CLIENT, context=context)
            outer_leaves.append(current_leaf())

        outer.callback = callback  # type: ignore[method-assign]

    _run("crawl", outer, config=RunConfig(leaf_limit=1))

    leaf = outer_leaves[0]
    assert leaf is not None
    assert outer_leaves[1] is leaf
    assert inner.seen
    for seen in inner.seen:
        if context is None:
            assert seen.leaf is leaf and seen.run is leaf.run
        else:
            assert seen.leaf is None
            assert seen.run is not None and seen.run.run_id == "inner"


def _in_pool() -> LeafContext | None:
    with ThreadPoolExecutor(1) as pool:
        context = contextvars.copy_context()
        return pool.submit(context.run, current_leaf).result()


def test_sync_thread_pool_handoff() -> None:
    handed: list[bool] = []

    def act(stage: str, url: str) -> None:
        if stage in ("consume", "callback"):
            leaf = current_leaf()
            handed.append(leaf is not None and _in_pool() is leaf)

    _run("crawl", _Plugin(act=act))

    assert handed and all(handed)


def test_async_handoff_and_outliving_task() -> None:
    async def main() -> None:
        finished = asyncio.Event()
        late: list[tuple[str, asyncio.Task[LeafContext | None]]] = []

        async def read_later() -> LeafContext | None:
            await finished.wait()
            return current_leaf()

        async def callback(record: str, other: object) -> None:
            leaf = current_leaf()
            assert leaf is not None
            assert await asyncio.to_thread(current_leaf) is leaf
            assert _in_pool() is leaf
            late.append((record, asyncio.create_task(read_later())))

        plugin = _AsyncPlugin()
        result = await async_run_crawl(
            Ref("r0"), cast(Any, plugin), _CLIENT, _CONFIG, callback
        )
        assert result.committed == 4
        finished.set()
        for url, task in late:
            assert await task is plugin.leaves("consume")[url]

    asyncio.run(main())


def test_leaf_context_value() -> None:
    plugin = _Plugin()
    _run("crawl", plugin)
    leaf = plugin.leaves("consume")["r0/a/1"]
    unhashable = LeafContext(
        run=leaf.run, ref=[], parent_ref={}, root_index=0, leaf_index=0
    )

    hash(unhashable)  # Must not raise.
    assert copy.deepcopy(unhashable) == unhashable
    assert copy.deepcopy(leaf) == leaf
    with pytest.raises(FrozenInstanceError):
        leaf.leaf_index = 1  # type: ignore[misc]
    assert all(f.kw_only for f in fields(LeafContext))
    for name in ("LeafContext", "current_leaf"):
        assert name in ladon.__all__
        assert name in ladon.run.__all__
