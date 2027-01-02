# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportArgumentType=false
# pyright: reportUnknownParameterType=false, reportMissingParameterType=false
"""Contract tests for async_run_crawl().

Async mocks are plain classes with async methods — no inheritance from
ladon plugins is required.  All test functions are async and run under
pytest-asyncio (asyncio_mode = "auto").

The ``client`` parameter is ``None`` throughout because the mock expanders
and sinks never use it; the async runner passes it through without
inspecting it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass

import pytest

from ladon.async_runner import async_run_crawl, execute_plan, plan_crawl
from ladon.networking.protocols import AsyncHttpClientProtocol
from ladon.plugins.async_protocol import (
    AsyncCrawlPlugin,
    AsyncExpander,
    AsyncSink,
    AsyncSource,
)
from ladon.plugins.errors import (
    AssetDownloadError,
    ChildListUnavailableError,
    ExpansionNotReadyError,
    LeafUnavailableError,
    PartialExpansionError,
)
from ladon.plugins.models import Expansion, Ref
from ladon.runner import CrawlPlan, RunConfig, RunResult

# ---------------------------------------------------------------------------
# Domain-neutral test types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _DemoRecord:
    name: str = "demo"


@dataclass(frozen=True)
class _DemoLeafRecord:
    leaf_id: str
    url: str


def _make_record() -> _DemoRecord:
    return _DemoRecord()


def _make_leaf(leaf_id: str, url: str) -> _DemoLeafRecord:
    return _DemoLeafRecord(leaf_id=leaf_id, url=url)


# ---------------------------------------------------------------------------
# Mock plugin — no inheritance required
# ---------------------------------------------------------------------------


class _MockAsyncExpander:
    def __init__(self, child_refs: list[Ref]) -> None:
        self._child_refs = child_refs

    async def expand(self, ref: object, client: object) -> Expansion:
        return Expansion(record=_make_record(), child_refs=self._child_refs)


class _MockAsyncSink:
    async def consume(self, ref: object, client: object) -> _DemoLeafRecord:
        r = ref if isinstance(ref, Ref) else Ref(url=str(ref))
        return _make_leaf(leaf_id=r.url.split("/")[-1], url=r.url)


class _TypedAsyncExpansionFailureSink:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def consume(self, ref: object, client: object) -> object:
        raise self._error


class _MockAsyncSource:
    async def discover(
        self, client: AsyncHttpClientProtocol
    ) -> Sequence[object]:
        return ()


class _MockAsyncPlugin:
    def __init__(self, child_refs: list[Ref]) -> None:
        self.source: AsyncSource = _MockAsyncSource()
        self.expanders: Sequence[AsyncExpander] = (
            _MockAsyncExpander(child_refs),
        )
        self.sink: AsyncSink = _MockAsyncSink()

    @property
    def name(self) -> str:
        return "mock_async_plugin"


_typed_async_plugin: AsyncCrawlPlugin = _MockAsyncPlugin([])


class _PreciseAsyncSource:
    async def discover(
        self, client: AsyncHttpClientProtocol
    ) -> Sequence[Ref[dict[str, str]]]:
        return (Ref("https://typed.example/top", {"kind": "top"}),)


class _PreciseAsyncExpander:
    async def expand(
        self,
        ref: Ref[dict[str, str]],
        client: AsyncHttpClientProtocol,
    ) -> Expansion[_DemoRecord, Ref[dict[str, int]]]:
        return Expansion(
            _DemoRecord(),
            (Ref(f"{ref.url}/leaf", {"leaf_id": 7}),),
        )


class _PreciseAsyncSink:
    async def consume(
        self,
        ref: Ref[dict[str, int]],
        client: AsyncHttpClientProtocol,
    ) -> _DemoLeafRecord:
        return _DemoLeafRecord(str(ref.raw["leaf_id"]), ref.url)


@dataclass(frozen=True)
class _PreciseAsyncPlugin:
    name: str = "precise_async_plugin"
    source: _PreciseAsyncSource = _PreciseAsyncSource()
    expanders: Sequence[_PreciseAsyncExpander] = (_PreciseAsyncExpander(),)
    sink: _PreciseAsyncSink = _PreciseAsyncSink()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def child_refs() -> list[Ref]:
    return [
        Ref(url="https://demo.example.com/leaf/1"),
        Ref(url="https://demo.example.com/leaf/2"),
        Ref(url="https://demo.example.com/leaf/3"),
    ]


@pytest.fixture()
def plugin(child_refs: list[Ref]) -> _MockAsyncPlugin:
    return _MockAsyncPlugin(child_refs)


@pytest.fixture()
def config() -> RunConfig:
    return RunConfig()


@pytest.fixture()
def top_ref() -> Ref:
    return Ref(url="https://demo.example.com/top/1")


@pytest.fixture()
def two_level_async_plugin() -> _MockAsyncPlugin:
    section = Ref(url="https://demo.example.com/section/1")
    leaf = Ref(url="https://demo.example.com/leaf/1")

    class _RootExpander:
        async def expand(self, ref: object, client: object) -> Expansion:
            return Expansion(_DemoRecord("root"), (section,))

    class _SectionExpander:
        async def expand(self, ref: object, client: object) -> Expansion:
            return Expansion(_DemoRecord("direct-parent"), (leaf,))

    plugin = _MockAsyncPlugin([])
    plugin.expanders = (_RootExpander(), _SectionExpander())
    return plugin


@pytest.mark.parametrize("entry_point", ["async_run_crawl", "execute_plan"])
@pytest.mark.parametrize("interrupt_index", [0, 1])
async def test_non_exception_base_exception_outranks_fatal_exception(
    entry_point: str,
    interrupt_index: int,
    top_ref: Ref,
) -> None:
    refs = [
        Ref(url="https://demo.example.com/leaf/asset"),
        Ref(url="https://demo.example.com/leaf/interrupt"),
    ]
    if interrupt_index == 0:
        refs.reverse()

    interruption = KeyboardInterrupt("stop now")

    interrupt_admitted = asyncio.Event()
    asset_failed = asyncio.Event()

    class _ConcurrentFatalSink:
        async def consume(self, ref: object, client: object) -> object:
            assert isinstance(ref, Ref)
            if ref.url.endswith("/asset"):
                await interrupt_admitted.wait()
                asset_failed.set()
                raise AssetDownloadError("asset failed")
            interrupt_admitted.set()
            await asset_failed.wait()
            raise interruption

    plugin = _MockAsyncPlugin(refs)
    plugin.sink = _ConcurrentFatalSink()
    config = RunConfig(async_concurrency=2)

    with pytest.raises(KeyboardInterrupt, match="stop now") as exc_info:
        async with asyncio.timeout(5):
            if entry_point == "async_run_crawl":
                await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]
            else:
                plan = CrawlPlan(
                    record=_make_record(), leaves=tuple(refs), errors=()
                )
                await execute_plan(plan, plugin, None, config)  # type: ignore[arg-type]

    assert exc_info.value is interruption


# ---------------------------------------------------------------------------
# RunConfig — async_concurrency validation
# ---------------------------------------------------------------------------


class TestRunConfigAsyncConcurrency:
    def test_default_concurrency_is_ten(self) -> None:
        assert RunConfig().async_concurrency == 10

    def test_concurrency_one_is_valid(self) -> None:
        assert RunConfig(async_concurrency=1).async_concurrency == 1

    def test_concurrency_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="async_concurrency"):
            RunConfig(async_concurrency=0)

    def test_concurrency_negative_raises(self) -> None:
        with pytest.raises(ValueError, match="async_concurrency"):
            RunConfig(async_concurrency=-5)

    def test_leaf_limit_unchanged_by_concurrency(self) -> None:
        cfg = RunConfig(leaf_limit=5, async_concurrency=3)
        assert cfg.leaf_limit == 5
        assert cfg.async_concurrency == 3


# ---------------------------------------------------------------------------
# Runner — happy path
# ---------------------------------------------------------------------------


class TestAsyncRunnerHappyPath:
    async def test_returns_run_result(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
    ) -> None:
        result = await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]
        assert isinstance(result, RunResult)

    async def test_leaves_consumed_count(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
    ) -> None:
        result = await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]
        assert result.leaves_consumed == 3
        assert result.committed == 3
        assert result.leaves_failed == 0
        assert result.errors == ()

    async def test_record_attached(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
    ) -> None:
        result = await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]
        assert isinstance(result.record, _DemoRecord)

    async def test_on_leaf_called_per_leaf(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
    ) -> None:
        calls: list[tuple[object, object]] = []

        async def on_leaf(leaf: object, parent: object) -> None:
            calls.append((leaf, parent))

        result = await async_run_crawl(  # type: ignore[arg-type]
            top_ref, plugin, None, config, on_leaf=on_leaf
        )
        assert len(calls) == 3
        assert result.committed == 3

    async def test_on_leaf_receives_leaf_and_parent(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
    ) -> None:
        captured: list[tuple[object, object]] = []

        async def on_leaf(leaf: object, parent: object) -> None:
            captured.append((leaf, parent))

        await async_run_crawl(top_ref, plugin, None, config, on_leaf=on_leaf)  # type: ignore[arg-type]
        leaf_ids = {leaf.leaf_id for leaf, _ in captured}  # type: ignore[union-attr]
        assert leaf_ids == {"1", "2", "3"}

    async def test_leaf_limit_respected(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
    ) -> None:
        result = await async_run_crawl(  # type: ignore[arg-type]
            top_ref, plugin, None, RunConfig(leaf_limit=2)
        )
        assert result.leaves_consumed == 2

    async def test_zero_leaf_limit_means_no_limit(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
    ) -> None:
        result = await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]
        assert result.leaves_consumed == 3

    async def test_zero_leaves_when_first_expander_returns_empty(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        p = _MockAsyncPlugin([])  # expander yields no children
        result = await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]
        assert result.leaves_consumed == 0
        assert result.committed == 0
        assert result.leaves_failed == 0
        assert result.errors == ()
        assert isinstance(result.record, _DemoRecord)


# ---------------------------------------------------------------------------
# Runner — error handling
# ---------------------------------------------------------------------------


class TestAsyncRunnerErrors:
    def test_async_run_crawl_documents_fatal_exceptions(self) -> None:
        assert async_run_crawl.__doc__ is not None
        assert "Raises:" in async_run_crawl.__doc__
        assert "BaseException" in async_run_crawl.__doc__

    async def test_empty_expanders_raises_value_error(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        p = _MockAsyncPlugin(child_refs)
        p.expanders = []
        with pytest.raises(ValueError, match="no expanders configured"):
            await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]

    async def test_expansion_not_ready_propagates(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        class _NotReadyExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                raise ExpansionNotReadyError("not ready")

        p = _MockAsyncPlugin(child_refs)
        p.expanders = [_NotReadyExpander()]
        with pytest.raises(ExpansionNotReadyError):
            await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]

    async def test_partial_expansion_propagates_from_first(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        class _PartialExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                raise PartialExpansionError("partial")

        p = _MockAsyncPlugin(child_refs)
        p.expanders = [_PartialExpander()]
        with pytest.raises(PartialExpansionError):
            await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]

    async def test_child_list_unavailable_propagates_from_first(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        class _BrokenExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                raise ChildListUnavailableError("API down")

        p = _MockAsyncPlugin(child_refs)
        p.expanders = [_BrokenExpander()]
        with pytest.raises(ChildListUnavailableError):
            await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]

    async def test_leaf_unavailable_is_non_fatal(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        refs = [
            Ref(url="https://demo.example.com/leaf/1"),
            Ref(url="https://demo.example.com/leaf/2"),
        ]

        class _FailingSink:
            async def consume(
                self, ref: object, client: object
            ) -> _DemoLeafRecord:
                r = ref if isinstance(ref, Ref) else Ref(url="")
                if r.url.endswith("/1"):
                    raise LeafUnavailableError("404")
                return _make_leaf(leaf_id="2", url=r.url)

        p = _MockAsyncPlugin(refs)
        p.sink = _FailingSink()
        result = await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]
        assert result.leaves_consumed == 1
        assert result.committed == 1
        assert result.leaves_failed == 1
        assert len(result.errors) == 1
        assert "consume failed" in result.errors[0]

    async def test_unexpected_consume_exception_is_recorded_and_run_continues(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        class _UnexpectedFailureSink:
            async def consume(self, ref: object, client: object) -> object:
                assert isinstance(ref, Ref)
                if ref.url.endswith("/2"):
                    raise RuntimeError("parser bug")
                return _make_leaf(leaf_id=ref.url.split("/")[-1], url=ref.url)

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _UnexpectedFailureSink()

        with caplog.at_level(logging.ERROR, logger="ladon.async_runner"):
            result = await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

        assert result.leaves_consumed == 2
        assert result.committed == 2
        assert result.leaves_failed == 1
        assert result.errors == ("ref[1] consume failed: parser bug",)
        assert caplog.records[0].getMessage() == (
            "leaf consume failed — ref[1] error=parser bug"
        )
        assert caplog.records[0].error_type == "RuntimeError"  # type: ignore[attr-defined]

    async def test_asset_download_error_from_consume_propagates(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        class _AssetFailureSink:
            async def consume(self, ref: object, client: object) -> object:
                raise AssetDownloadError("asset unavailable")

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _AssetFailureSink()

        with pytest.raises(AssetDownloadError, match="asset unavailable"):
            await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

    async def test_expansion_not_ready_from_consume_propagates(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _TypedAsyncExpansionFailureSink(
            ExpansionNotReadyError("not ready yet")
        )

        with pytest.raises(ExpansionNotReadyError, match="not ready yet"):
            await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

    async def test_all_fatal_batch_outcomes_are_logged_before_first_propagates(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Every leaf is admitted before the first one fails, in source order.
        turns = [asyncio.Event() for _ in child_refs]

        class _AssetFailureSink:
            async def consume(self, ref: object, client: object) -> object:
                assert isinstance(ref, Ref)
                index = child_refs.index(ref)
                if index == len(child_refs) - 1:
                    turns[0].set()
                await turns[index].wait()
                if index + 1 < len(turns):
                    turns[index + 1].set()
                raise AssetDownloadError(f"asset unavailable: {ref.url}")

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _AssetFailureSink()

        with (
            caplog.at_level(logging.ERROR, logger="ladon.async_runner"),
            pytest.raises(
                AssetDownloadError, match="asset unavailable: .*/leaf/1"
            ),
        ):
            async with asyncio.timeout(5):
                await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

        fatal_logs = [
            record
            for record in caplog.records
            if getattr(record, "error_type", None) == "AssetDownloadError"
        ]
        assert [record.ref_index for record in fatal_logs] == [0, 1, 2]  # type: ignore[attr-defined]
        assert [record.error for record in fatal_logs] == [  # type: ignore[attr-defined]
            f"asset unavailable: {ref.url}" for ref in child_refs
        ]

    async def test_cancelled_consume_propagates(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        cancellation = asyncio.CancelledError("cancel leaf 2")

        class _CancelledSink:
            async def consume(self, ref: object, client: object) -> object:
                assert isinstance(ref, Ref)
                if ref.url.endswith("/2"):
                    raise cancellation
                return _make_leaf(leaf_id=ref.url.split("/")[-1], url=ref.url)

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _CancelledSink()

        with pytest.raises(
            asyncio.CancelledError, match="cancel leaf 2"
        ) as exc_info:
            await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

        assert exc_info.value is cancellation

    async def test_cancelled_callback_propagates_original_exception(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        plugin = _MockAsyncPlugin(child_refs)
        cancellation = asyncio.CancelledError("cancel persistence")

        async def cancelled_callback(record: object, parent: object) -> None:
            raise cancellation

        with pytest.raises(
            asyncio.CancelledError, match="cancel persistence"
        ) as exc_info:
            await async_run_crawl(
                top_ref,
                plugin,
                None,  # type: ignore[arg-type]
                config,
                on_leaf=cancelled_callback,
            )

        assert exc_info.value is cancellation
        assert async_run_crawl.__doc__ is not None
        assert "consume or ``on_leaf``" in async_run_crawl.__doc__

    async def test_keyboard_interrupt_from_consume_propagates_original(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        interruption = KeyboardInterrupt("interrupt async consume")

        class _InterruptingSink:
            async def consume(self, ref: object, client: object) -> object:
                raise interruption

        plugin = _MockAsyncPlugin(
            [Ref(url="https://demo.example.com/leaf/interrupt")]
        )
        plugin.sink = _InterruptingSink()

        with pytest.raises(
            KeyboardInterrupt, match="interrupt async consume"
        ) as exc_info:
            await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

        assert exc_info.value is interruption

    async def test_keyboard_interrupt_from_callback_propagates_original(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        interruption = KeyboardInterrupt("interrupt async callback")

        async def interrupting_callback(record: object, parent: object) -> None:
            raise interruption

        plugin = _MockAsyncPlugin(
            [Ref(url="https://demo.example.com/leaf/interrupt")]
        )

        with pytest.raises(
            KeyboardInterrupt, match="interrupt async callback"
        ) as exc_info:
            await async_run_crawl(
                top_ref,
                plugin,
                None,  # type: ignore[arg-type]
                config,
                on_leaf=interrupting_callback,
            )

        assert exc_info.value is interruption

    async def test_non_exception_base_exception_from_consume_propagates(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        class _LeafAbort(BaseException):
            pass

        class _AbortingSink:
            async def consume(self, ref: object, client: object) -> object:
                raise _LeafAbort("abort leaf task")

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _AbortingSink()

        with pytest.raises(_LeafAbort, match="abort leaf task"):
            await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

    async def test_all_leaves_fail_returns_result_not_exception(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        class _AlwaysFailSink:
            async def consume(self, ref: object, client: object) -> object:
                raise LeafUnavailableError("always fails")

        p = _MockAsyncPlugin(child_refs)
        p.sink = _AlwaysFailSink()
        result = await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]
        assert result.leaves_consumed == 0
        assert result.committed == 0
        assert result.leaves_failed == 3

    async def test_on_leaf_not_called_for_failed_leaves(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        refs = [
            Ref(url="https://demo.example.com/leaf/1"),
            Ref(url="https://demo.example.com/leaf/2"),
        ]

        class _FailingSink:
            async def consume(
                self, ref: object, client: object
            ) -> _DemoLeafRecord:
                r = ref if isinstance(ref, Ref) else Ref(url="")
                if r.url.endswith("/2"):
                    raise LeafUnavailableError("missing")
                return _make_leaf(leaf_id="1", url=r.url)

        calls: list[object] = []

        async def on_leaf(leaf: object, parent: object) -> None:
            calls.append(leaf)

        p = _MockAsyncPlugin(refs)
        p.sink = _FailingSink()
        result = await async_run_crawl(top_ref, p, None, config, on_leaf=on_leaf)  # type: ignore[arg-type]
        assert (
            len(calls) == 1
        )  # only the successful leaf triggered the callback
        assert result.leaves_consumed == 1
        assert result.committed == 1
        assert result.leaves_failed == 1

    async def test_on_leaf_exception_is_non_fatal(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        async def _failing_on_leaf(leaf: object, parent: object) -> None:
            raise RuntimeError("DB write failed")

        p = _MockAsyncPlugin(child_refs)
        result = await async_run_crawl(  # type: ignore[arg-type]
            top_ref, p, None, config, on_leaf=_failing_on_leaf
        )
        assert result.leaves_consumed == 3
        assert result.committed == 0
        assert result.leaves_failed == 0
        assert len(result.errors) == 3
        assert all("callback failed" in e for e in result.errors)

    async def test_runresult_invariant(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        config: RunConfig,
    ) -> None:
        """Consumed and failed leaves add up when none is rejected or not ready."""

        # Scenario A: all succeed, no callback
        p = _MockAsyncPlugin(child_refs)
        r = await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]
        assert r.leaves_consumed + r.leaves_failed == len(child_refs)

        # Scenario B: all consume() fail
        class _AlwaysFailSink:
            async def consume(self, ref: object, client: object) -> object:
                raise LeafUnavailableError("always fails")

        p2 = _MockAsyncPlugin(child_refs)
        p2.sink = _AlwaysFailSink()
        r2 = await async_run_crawl(top_ref, p2, None, config)  # type: ignore[arg-type]
        assert r2.leaves_consumed + r2.leaves_failed == len(child_refs)

        # Scenario C: all consume() succeed, all callbacks fail
        async def _failing_cb(leaf: object, parent: object) -> None:
            raise RuntimeError("db down")

        p3 = _MockAsyncPlugin(child_refs)
        r3 = await async_run_crawl(top_ref, p3, None, config, on_leaf=_failing_cb)  # type: ignore[arg-type]
        assert r3.leaves_consumed + r3.leaves_failed == len(child_refs)

        # Scenario D: leaf_limit applied — invariant is over Phase 3 leaves only
        p4 = _MockAsyncPlugin(child_refs)
        r4 = await async_run_crawl(  # type: ignore[arg-type]
            top_ref, p4, None, RunConfig(leaf_limit=1)
        )
        assert r4.leaves_consumed + r4.leaves_failed == 1


# ---------------------------------------------------------------------------
# Phase 3 concurrency
# ---------------------------------------------------------------------------


class TestPhase3Concurrency:
    async def test_semaphore_limits_concurrent_sink_calls(
        self,
        top_ref: Ref,
    ) -> None:
        """At most async_concurrency sink calls run concurrently."""
        active = 0
        peak = 0
        n_leaves = 6

        class _SlowSink:
            async def consume(self, ref: object, client: object) -> object:
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(
                    0
                )  # yield — other tasks may enter semaphore
                active -= 1
                return object()

        refs = [
            Ref(url=f"https://example.com/leaf/{i}") for i in range(n_leaves)
        ]
        p = _MockAsyncPlugin(refs)
        p.sink = _SlowSink()
        result = await async_run_crawl(  # type: ignore[arg-type]
            top_ref, p, None, RunConfig(async_concurrency=2)
        )
        assert result.leaves_consumed == n_leaves
        assert peak <= 2

    async def test_concurrency_one_processes_leaves_sequentially(
        self,
        top_ref: Ref,
    ) -> None:
        """async_concurrency=1 means each leaf completes before the next starts."""
        order: list[str] = []
        n_leaves = 4

        class _OrderedSink:
            async def consume(self, ref: object, client: object) -> object:
                r = ref if isinstance(ref, Ref) else Ref(url="")
                leaf_id = r.url.split("/")[-1]
                order.append(f"start:{leaf_id}")
                await asyncio.sleep(0)
                order.append(f"end:{leaf_id}")
                return object()

        refs = [
            Ref(url=f"https://example.com/leaf/{i}") for i in range(n_leaves)
        ]
        p = _MockAsyncPlugin(refs)
        p.sink = _OrderedSink()
        result = await async_run_crawl(  # type: ignore[arg-type]
            top_ref, p, None, RunConfig(async_concurrency=1)
        )
        assert result.leaves_consumed == n_leaves
        # With concurrency=1, each (start:N, end:N) pair is contiguous.
        for i in range(0, len(order), 2):
            leaf_id = order[i].split(":")[1]
            assert order[i] == f"start:{leaf_id}"
            assert order[i + 1] == f"end:{leaf_id}"


# ---------------------------------------------------------------------------
# Multi-expander traversal
# ---------------------------------------------------------------------------


class TestMultiExpander:
    async def test_parent_context_comes_from_second_expander(
        self,
        top_ref: Ref,
        config: RunConfig,
        two_level_async_plugin: _MockAsyncPlugin,
    ) -> None:
        parents: list[object] = []

        # ParentT is deliberately object because ADR-015 erases chain interiors.
        async def on_leaf(record: _DemoLeafRecord, parent: object) -> None:
            parents.append(parent)

        result = await async_run_crawl(
            top_ref,
            two_level_async_plugin,
            None,  # type: ignore[arg-type]
            config,
            on_leaf=on_leaf,
        )
        assert result.leaves_consumed == 1
        assert parents == [_DemoRecord("direct-parent")]

    async def test_all_leaves_reached(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        section_a = Ref(url="https://demo.example.com/section/a")
        section_b = Ref(url="https://demo.example.com/section/b")
        item_1 = Ref(url="https://demo.example.com/item/1")
        item_2 = Ref(url="https://demo.example.com/item/2")
        item_3 = Ref(url="https://demo.example.com/item/3")

        class _CatalogExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                return Expansion(
                    record=_DemoRecord(name="catalog"),
                    child_refs=[section_a, section_b],
                )

        class _SectionExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                r = ref if isinstance(ref, Ref) else Ref(url="")
                if r.url.endswith("/a"):
                    return Expansion(
                        record=_DemoRecord(name="section_a"),
                        child_refs=[item_1, item_2],
                    )
                return Expansion(
                    record=_DemoRecord(name="section_b"),
                    child_refs=[item_3],
                )

        p = _MockAsyncPlugin([])
        p.expanders = [_CatalogExpander(), _SectionExpander()]
        result = await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]
        assert result.leaves_consumed == 3
        assert result.leaves_failed == 0

    async def test_intermediate_expansion_not_ready_propagates(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        class _FirstExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                return Expansion(
                    record=_make_record(),
                    child_refs=[Ref(url="https://demo.example.com/section/a")],
                )

        class _NotReadyExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                raise ExpansionNotReadyError("section not live yet")

        p = _MockAsyncPlugin([])
        p.expanders = [_FirstExpander(), _NotReadyExpander()]
        with pytest.raises(ExpansionNotReadyError):
            await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]

    async def test_intermediate_partial_expansion_is_isolated(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        section_a = Ref(url="https://demo.example.com/section/a")
        section_b = Ref(url="https://demo.example.com/section/b")
        item_1 = Ref(url="https://demo.example.com/item/1")

        class _FirstExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                return Expansion(
                    record=_make_record(),
                    child_refs=[section_a, section_b],
                )

        class _SectionExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                r = ref if isinstance(ref, Ref) else Ref(url="")
                if r.url.endswith("/a"):
                    raise PartialExpansionError("section_a unavailable")
                return Expansion(record=_make_record(), child_refs=[item_1])

        p = _MockAsyncPlugin([])
        p.expanders = [_FirstExpander(), _SectionExpander()]
        result = await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]
        assert result.leaves_consumed == 1
        assert result.leaves_failed == 0
        assert len(result.errors) == 1
        assert "section_a" in result.errors[0]

    async def test_intermediate_child_list_unavailable_is_isolated(
        self,
        top_ref: Ref,
        config: RunConfig,
    ) -> None:
        section_a = Ref(url="https://demo.example.com/section/a")
        section_b = Ref(url="https://demo.example.com/section/b")
        item_1 = Ref(url="https://demo.example.com/item/1")

        class _FirstExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                return Expansion(
                    record=_make_record(),
                    child_refs=[section_a, section_b],
                )

        class _SectionExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                r = ref if isinstance(ref, Ref) else Ref(url="")
                if r.url.endswith("/b"):
                    raise ChildListUnavailableError("API down")
                return Expansion(record=_make_record(), child_refs=[item_1])

        p = _MockAsyncPlugin([])
        p.expanders = [_FirstExpander(), _SectionExpander()]
        result = await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]
        assert result.leaves_consumed == 1
        assert result.leaves_failed == 0
        assert len(result.errors) == 1
        assert "section/b" in result.errors[0]


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


class TestAsyncRunnerLogging:
    async def test_start_and_finish_logged(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.INFO, logger="ladon.async_runner"):
            await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

        messages = [r.message for r in caplog.records]
        assert any("async_run_crawl started" in m for m in messages)
        assert any("async_run_crawl finished" in m for m in messages)

    async def test_start_record_has_plugin_and_ref(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.INFO, logger="ladon.async_runner"):
            await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

        start = next(r for r in caplog.records if "started" in r.message)
        assert start.plugin == "mock_async_plugin"  # type: ignore[attr-defined]
        assert start.ref == str(top_ref)  # type: ignore[attr-defined]

    async def test_finish_record_has_counts(
        self,
        top_ref: Ref,
        plugin: _MockAsyncPlugin,
        config: RunConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.INFO, logger="ladon.async_runner"):
            await async_run_crawl(top_ref, plugin, None, config)  # type: ignore[arg-type]

        finish = next(r for r in caplog.records if "finished" in r.message)
        assert finish.leaves_consumed == 3  # type: ignore[attr-defined]
        assert finish.leaves_persisted == 3  # type: ignore[attr-defined]
        assert finish.leaves_failed == 0  # type: ignore[attr-defined]

    async def test_leaf_unavailable_emits_warning(
        self,
        top_ref: Ref,
        config: RunConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        class _FailSink:
            async def consume(self, ref: object, client: object) -> object:
                raise LeafUnavailableError("gone")

        p = _MockAsyncPlugin([Ref(url="https://demo.example.com/leaf/1")])
        p.sink = _FailSink()

        with caplog.at_level(logging.WARNING, logger="ladon.async_runner"):
            await async_run_crawl(top_ref, p, None, config)  # type: ignore[arg-type]

        warn = next(
            r for r in caplog.records if "leaf unavailable" in r.message
        )
        assert warn.levelno == logging.WARNING
        assert warn.plugin == "mock_async_plugin"  # type: ignore[attr-defined]
        assert warn.ref_index == 0  # type: ignore[attr-defined]
        assert warn.error == "gone"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Top-level exports
# ---------------------------------------------------------------------------


class TestTopLevelExports:
    def test_async_run_crawl_importable_from_ladon(self) -> None:
        from ladon import async_run_crawl as _arc

        assert _arc is async_run_crawl

    def test_async_http_client_importable_from_ladon(self) -> None:
        from ladon import AsyncHttpClient
        from ladon.networking.async_client import AsyncHttpClient as _AHC

        assert AsyncHttpClient is _AHC


# ---------------------------------------------------------------------------
# plan_crawl — Phase 1 only (async)
# ---------------------------------------------------------------------------


class TestPlanCrawl:
    async def test_returns_crawl_plan(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        assert isinstance(plan, CrawlPlan)

    async def test_leaf_count_matches_expander_output(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        assert len(plan.leaves) == 3

    async def test_record_set_from_first_expander(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        assert isinstance(plan.record, _DemoRecord)

    async def test_no_errors_on_clean_run(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        assert plan.errors == ()

    async def test_empty_plugin_raises_value_error(
        self, top_ref: Ref, child_refs: list[Ref]
    ) -> None:
        p = _MockAsyncPlugin(child_refs)
        p.expanders = []
        with pytest.raises(ValueError, match="no expanders configured"):
            await plan_crawl(top_ref, p, None)  # type: ignore[arg-type]

    async def test_expansion_not_ready_propagates(self, top_ref: Ref) -> None:
        class _NotReadyExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                raise ExpansionNotReadyError("not ready")

        p = _MockAsyncPlugin([])
        p.expanders = [_NotReadyExpander()]
        with pytest.raises(ExpansionNotReadyError):
            await plan_crawl(top_ref, p, None)  # type: ignore[arg-type]

    async def test_branch_error_on_non_first_expander_is_isolated(
        self, top_ref: Ref
    ) -> None:
        parent_refs = [
            Ref(url="https://demo.example.com/parent/1"),
            Ref(url="https://demo.example.com/parent/2"),
        ]
        first_expander = _MockAsyncExpander(parent_refs)

        class _BranchErrorExpander:
            async def expand(self, ref: object, client: object) -> Expansion:
                if "parent/1" in str(ref):
                    raise PartialExpansionError("branch failed")
                return Expansion(
                    record=_make_record(),
                    child_refs=[Ref(url="https://demo.example.com/leaf/ok")],
                )

        p = _MockAsyncPlugin([])
        p.expanders = [first_expander, _BranchErrorExpander()]
        plan = await plan_crawl(top_ref, p, None)  # type: ignore[arg-type]
        assert len(plan.leaves) == 1
        assert len(plan.errors) == 1
        assert "branch" in plan.errors[0]

    async def test_multi_expander_chain_leaf_count(self, top_ref: Ref) -> None:
        parent_refs = [
            Ref(url="https://demo.example.com/parent/1"),
            Ref(url="https://demo.example.com/parent/2"),
        ]
        child_refs = [
            Ref(url="https://demo.example.com/child/a"),
            Ref(url="https://demo.example.com/child/b"),
        ]
        p = _MockAsyncPlugin([])
        p.expanders = [
            _MockAsyncExpander(parent_refs),
            _MockAsyncExpander(child_refs),
        ]
        plan = await plan_crawl(top_ref, p, None)  # type: ignore[arg-type]
        # 2 parents × 2 children each = 4 total leaves
        assert len(plan.leaves) == 4


# ---------------------------------------------------------------------------
# execute_plan — Phase 3 only (async)
# ---------------------------------------------------------------------------


class TestExecutePlan:
    async def test_precise_plan_leaf_type_flows_to_callback(self) -> None:
        plugin = _PreciseAsyncPlugin()
        plan = await plan_crawl(
            Ref("https://typed.example/top", {"kind": "top"}),
            plugin,
            None,  # type: ignore[arg-type]
        )
        leaf_ref: Ref[dict[str, int]] = plan.leaves[0]
        seen: list[tuple[_DemoLeafRecord, Ref[dict[str, int]]]] = []

        async def on_planned_leaf(
            record: _DemoLeafRecord, ref: Ref[dict[str, int]]
        ) -> None:
            seen.append((record, ref))

        await execute_plan(
            plan,
            plugin,
            None,  # type: ignore[arg-type]
            RunConfig(),
            on_planned_leaf=on_planned_leaf,
        )
        assert leaf_ref.raw["leaf_id"] == 7
        assert seen == [(_DemoLeafRecord("7", leaf_ref.url), leaf_ref)]

    async def test_returns_run_result(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        result = await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]
        assert isinstance(result, RunResult)

    async def test_all_leaves_consumed(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        result = await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]
        assert result.leaves_consumed == 3
        assert result.committed == 3
        assert result.leaves_failed == 0

    async def test_record_carried_from_plan(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        result = await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]
        assert result.record is plan.record

    async def test_on_leaf_receives_leaf_record_and_leaf_ref(
        self, top_ref: Ref, plugin: _MockAsyncPlugin, child_refs: list[Ref]
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        calls: list[tuple[object, object]] = []

        async def on_leaf(record: object, ref: object) -> None:
            calls.append((record, ref))

        await execute_plan(
            plan,
            plugin,
            None,  # type: ignore[arg-type]
            RunConfig(),
            on_planned_leaf=on_leaf,
        )
        assert len(calls) == 3
        for _, ref in calls:
            assert isinstance(ref, Ref)
        received_urls = {ref.url for _, ref in calls}  # type: ignore[union-attr]
        expected_urls = {r.url for r in child_refs}
        assert received_urls == expected_urls

    async def test_leaf_unavailable_counted_as_failed(
        self, top_ref: Ref
    ) -> None:
        refs = [
            Ref(url="https://demo.example.com/leaf/1"),
            Ref(url="https://demo.example.com/leaf/2"),
            Ref(url="https://demo.example.com/leaf/3"),
        ]

        class _PartialAsyncSink:
            async def consume(self, ref: object, client: object) -> object:
                r = ref if isinstance(ref, Ref) else Ref(url=str(ref))
                if r.url.endswith("/2"):
                    raise LeafUnavailableError("missing")
                return _make_leaf(leaf_id=r.url.split("/")[-1], url=r.url)

        p = _MockAsyncPlugin(refs)
        p.sink = _PartialAsyncSink()
        plan = await plan_crawl(top_ref, p, None)  # type: ignore[arg-type]
        result = await execute_plan(plan, p, None, RunConfig())  # type: ignore[arg-type]
        assert result.leaves_consumed == 2
        assert result.leaves_failed == 1
        assert result.leaves_consumed + result.leaves_failed == 3

    async def test_unexpected_consume_exception_is_recorded_and_run_continues(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        class _UnexpectedFailureSink:
            async def consume(self, ref: object, client: object) -> object:
                assert isinstance(ref, Ref)
                if ref.url.endswith("/2"):
                    raise RuntimeError("parser bug")
                return _make_leaf(leaf_id=ref.url.split("/")[-1], url=ref.url)

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _UnexpectedFailureSink()
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        progress_calls: list[tuple[int, int]] = []

        with caplog.at_level(logging.ERROR, logger="ladon.async_runner"):
            result = await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(),
                on_progress=lambda done, total: progress_calls.append(
                    (done, total)
                ),
            )

        assert result.leaves_consumed == 2
        assert result.committed == 2
        assert result.leaves_failed == 1
        assert result.errors == ("ref[1] consume failed: parser bug",)
        assert sorted(progress_calls) == [(1, 3), (2, 3), (3, 3)]
        assert caplog.records[0].getMessage() == (
            "leaf consume failed — ref[1] error=parser bug"
        )
        assert caplog.records[0].error_type == "RuntimeError"  # type: ignore[attr-defined]

    async def test_asset_download_error_from_consume_propagates(
        self, top_ref: Ref, child_refs: list[Ref]
    ) -> None:
        class _AssetFailureSink:
            async def consume(self, ref: object, client: object) -> object:
                raise AssetDownloadError("asset unavailable")

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _AssetFailureSink()
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        progress_calls: list[tuple[int, int]] = []

        with pytest.raises(AssetDownloadError, match="asset unavailable"):
            await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(leaf_limit=1),
                on_progress=lambda done, total: progress_calls.append(
                    (done, total)
                ),
            )

        assert progress_calls == [(1, 1)]

    async def test_child_list_unavailable_from_consume_propagates(
        self, child_refs: list[Ref]
    ) -> None:
        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _TypedAsyncExpansionFailureSink(
            ChildListUnavailableError("child list unavailable")
        )
        plan = CrawlPlan(
            record=_make_record(), leaves=tuple(child_refs), errors=()
        )
        progress_calls: list[tuple[int, int]] = []

        with pytest.raises(
            ChildListUnavailableError, match="child list unavailable"
        ):
            await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(leaf_limit=1),
                on_progress=lambda done, total: progress_calls.append(
                    (done, total)
                ),
            )

        assert progress_calls == [(1, 1)]

    async def test_execute_plan_logs_every_fatal_batch_outcome(
        self,
        child_refs: list[Ref],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Every leaf is admitted before the first one fails, in source order.
        turns = [asyncio.Event() for _ in child_refs]

        class _AssetFailureSink:
            async def consume(self, ref: object, client: object) -> object:
                assert isinstance(ref, Ref)
                index = child_refs.index(ref)
                if index == len(child_refs) - 1:
                    turns[0].set()
                await turns[index].wait()
                if index + 1 < len(turns):
                    turns[index + 1].set()
                raise AssetDownloadError(f"asset unavailable: {ref.url}")

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _AssetFailureSink()
        plan = CrawlPlan(
            record=_make_record(), leaves=tuple(child_refs), errors=()
        )

        with (
            caplog.at_level(logging.ERROR, logger="ladon.async_runner"),
            pytest.raises(
                AssetDownloadError, match="asset unavailable: .*/leaf/1"
            ),
        ):
            async with asyncio.timeout(5):
                await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]

        fatal_logs = [
            record
            for record in caplog.records
            if getattr(record, "error_type", None) == "AssetDownloadError"
        ]
        assert [record.ref_index for record in fatal_logs] == [0, 1, 2]  # type: ignore[attr-defined]

    def test_execute_plan_documents_fatal_exceptions(self) -> None:
        assert execute_plan.__doc__ is not None
        assert "Raises:" in execute_plan.__doc__
        assert "AssetDownloadError" in execute_plan.__doc__
        assert "asyncio.CancelledError" in execute_plan.__doc__
        assert "BaseException" in execute_plan.__doc__

    async def test_cancelled_consume_propagates(
        self,
        top_ref: Ref,
        child_refs: list[Ref],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        cancellation = asyncio.CancelledError("cancel leaf 2")

        class _CancelledSink:
            async def consume(self, ref: object, client: object) -> object:
                assert isinstance(ref, Ref)
                if ref.url.endswith("/2"):
                    raise cancellation
                return _make_leaf(leaf_id=ref.url.split("/")[-1], url=ref.url)

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _CancelledSink()
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        progress_calls: list[tuple[int, int]] = []

        with (
            caplog.at_level(logging.ERROR, logger="ladon.async_runner"),
            pytest.raises(
                asyncio.CancelledError, match="cancel leaf 2"
            ) as exc_info,
        ):
            await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(),
                on_progress=lambda done, total: progress_calls.append(
                    (done, total)
                ),
            )

        assert exc_info.value is cancellation
        # The third leaf was still queued, so it is skipped.
        assert progress_calls == [(1, 3), (2, 3)]
        cancellation_logs = [
            record
            for record in caplog.records
            if getattr(record, "error_type", None) == "CancelledError"
        ]
        assert len(cancellation_logs) == 1
        assert "failed" not in cancellation_logs[0].getMessage()

    async def test_non_exception_base_exception_from_consume_propagates(
        self, top_ref: Ref, child_refs: list[Ref]
    ) -> None:
        class _LeafAbort(BaseException):
            pass

        class _AbortingSink:
            async def consume(self, ref: object, client: object) -> object:
                raise _LeafAbort("abort leaf task")

        plugin = _MockAsyncPlugin(child_refs)
        plugin.sink = _AbortingSink()
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]

        with pytest.raises(_LeafAbort, match="abort leaf task"):
            await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]

    async def test_keyboard_interrupt_from_consume_propagates_original(
        self,
    ) -> None:
        interruption = KeyboardInterrupt("interrupt planned consume")

        class _InterruptingSink:
            async def consume(self, ref: object, client: object) -> object:
                raise interruption

        leaf_ref = Ref(url="https://demo.example.com/leaf/interrupt")
        plugin = _MockAsyncPlugin([leaf_ref])
        plugin.sink = _InterruptingSink()
        plan = CrawlPlan(record=_make_record(), leaves=(leaf_ref,), errors=())

        with pytest.raises(
            KeyboardInterrupt, match="interrupt planned consume"
        ) as exc_info:
            await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]

        assert exc_info.value is interruption

    async def test_keyboard_interrupt_from_callback_propagates_original(
        self,
    ) -> None:
        interruption = KeyboardInterrupt("interrupt planned callback")

        async def interrupting_callback(record: object, ref: object) -> None:
            raise interruption

        leaf_ref = Ref(url="https://demo.example.com/leaf/interrupt")
        plugin = _MockAsyncPlugin([leaf_ref])
        plan = CrawlPlan(record=_make_record(), leaves=(leaf_ref,), errors=())

        with pytest.raises(
            KeyboardInterrupt, match="interrupt planned callback"
        ) as exc_info:
            await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(),
                on_planned_leaf=interrupting_callback,
            )

        assert exc_info.value is interruption

    async def test_cancelling_executor_still_cancels_gather(self) -> None:
        sink_started = asyncio.Event()

        class _BlockingSink:
            async def consume(self, ref: object, client: object) -> object:
                sink_started.set()
                await asyncio.Event().wait()

        plugin = _MockAsyncPlugin([])
        plugin.sink = _BlockingSink()
        plan = CrawlPlan(
            record=_make_record(),
            leaves=(Ref(url="https://demo.example.com/leaf/1"),),
            errors=(),
        )
        execution = asyncio.create_task(
            execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]
        )
        await sink_started.wait()

        execution.cancel("cancel executor")

        with pytest.raises(asyncio.CancelledError):
            await execution

    async def test_on_leaf_callback_failure_counted(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]

        async def bad_callback(record: object, ref: object) -> None:
            raise RuntimeError("db exploded")

        result = await execute_plan(
            plan,
            plugin,
            None,  # type: ignore[arg-type]
            RunConfig(),
            on_planned_leaf=bad_callback,
        )
        assert result.leaves_consumed == 3
        assert result.committed == 0
        assert result.leaves_failed == 0
        assert len(result.errors) == 3

    async def test_leaf_limit_applied(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        result = await execute_plan(plan, plugin, None, RunConfig(leaf_limit=2))  # type: ignore[arg-type]
        assert result.leaves_consumed == 2

    async def test_plan_errors_carried_into_result(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = CrawlPlan(
            record=_make_record(),
            leaves=(Ref(url="https://demo.example.com/leaf/1"),),
            errors=("expander branch 'x': failed",),
        )
        result = await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]
        assert any("expander branch" in e for e in result.errors)

    async def test_on_progress_called_after_each_leaf(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        progress_calls: list[tuple[int, int]] = []

        def on_progress(done: int, total: int) -> None:
            progress_calls.append((done, total))

        await execute_plan(
            plan, plugin, None, RunConfig(), on_progress=on_progress  # type: ignore[arg-type]
        )
        assert len(progress_calls) == 3
        # Each call increments done; final total is always 3
        assert all(t == 3 for _, t in progress_calls)
        assert sorted(d for d, _ in progress_calls) == [1, 2, 3]

    async def test_no_on_leaf_committed_equals_consumed(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        result = await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]
        assert result.committed == result.leaves_consumed

    async def test_empty_plan_returns_zero_result(
        self, plugin: _MockAsyncPlugin
    ) -> None:
        plan = CrawlPlan(
            record=_make_record(),
            leaves=(),
            errors=("branch err",),
        )
        result = await execute_plan(plan, plugin, None, RunConfig())  # type: ignore[arg-type]
        assert result.leaves_consumed == 0
        assert result.committed == 0
        assert result.leaves_failed == 0
        assert result.errors == ("branch err",)

    async def test_empty_plan_on_progress_never_called(
        self, plugin: _MockAsyncPlugin
    ) -> None:
        plan = CrawlPlan(record=_make_record(), leaves=(), errors=())
        calls: list[object] = []
        await execute_plan(
            plan,
            plugin,
            None,  # type: ignore[arg-type]
            RunConfig(),
            on_progress=lambda d, t: calls.append((d, t)),
        )
        assert calls == []

    async def test_rejects_async_on_progress_before_leaf_processing(
        self, plugin: _MockAsyncPlugin
    ) -> None:
        assert execute_plan.__doc__ is not None
        assert "TypeError" in execute_plan.__doc__

        plan = CrawlPlan(
            record=_make_record(),
            leaves=(Ref(url="https://demo.example.com/leaf/1"),),
            errors=(),
        )

        async def async_callback(done: int, total: int) -> None:
            pass

        with pytest.raises(
            TypeError, match="on_progress must be a synchronous callable"
        ):
            await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(),
                on_progress=async_callback,
            )

    async def test_rejects_async_callable_object_as_on_progress(
        self, plugin: _MockAsyncPlugin
    ) -> None:
        plan = CrawlPlan(
            record=_make_record(),
            leaves=(Ref(url="https://demo.example.com/leaf/1"),),
            errors=(),
        )

        class _AsyncProgress:
            async def __call__(self, done: int, total: int) -> None:
                pass

        with pytest.raises(
            TypeError, match="on_progress must be a synchronous callable"
        ):
            await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(),
                on_progress=_AsyncProgress(),
            )

    async def test_on_progress_called_after_sink_failure(
        self, top_ref: Ref
    ) -> None:
        class _FailingSink:
            async def consume(self, ref: object, client: object) -> object:
                raise LeafUnavailableError("gone")

        refs = [Ref(url="https://demo.example.com/leaf/1")]
        p = _MockAsyncPlugin(refs)
        p.sink = _FailingSink()
        plan = await plan_crawl(top_ref, p, None)  # type: ignore[arg-type]
        progress_calls: list[tuple[int, int]] = []
        await execute_plan(
            plan,
            p,
            None,  # type: ignore[arg-type]
            RunConfig(),
            on_progress=lambda d, t: progress_calls.append((d, t)),
        )
        assert progress_calls == [(1, 1)]

    async def test_on_progress_called_after_on_leaf_failure(
        self, top_ref: Ref
    ) -> None:
        refs = [Ref(url="https://demo.example.com/leaf/1")]
        p = _MockAsyncPlugin(refs)
        plan = await plan_crawl(top_ref, p, None)  # type: ignore[arg-type]
        progress_calls: list[tuple[int, int]] = []

        async def failing_callback(record: object, ref: object) -> None:
            raise RuntimeError("db fail")

        await execute_plan(
            plan,
            p,
            None,  # type: ignore[arg-type]
            RunConfig(),
            on_planned_leaf=failing_callback,
            on_progress=lambda d, t: progress_calls.append((d, t)),
        )
        assert progress_calls == [(1, 1)]

    async def test_on_progress_called_before_fatal_on_leaf_propagates(
        self, top_ref: Ref
    ) -> None:
        refs = [Ref(url="https://demo.example.com/leaf/1")]
        plugin = _MockAsyncPlugin(refs)
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        progress_calls: list[tuple[int, int]] = []
        cancellation = asyncio.CancelledError("cancel persistence")

        async def cancelled_callback(record: object, ref: object) -> None:
            raise cancellation

        with pytest.raises(
            asyncio.CancelledError, match="cancel persistence"
        ) as exc_info:
            await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(),
                on_planned_leaf=cancelled_callback,
                on_progress=lambda done, total: progress_calls.append(
                    (done, total)
                ),
            )

        assert exc_info.value is cancellation
        assert progress_calls == [(1, 1)]
        assert execute_plan.__doc__ is not None
        assert "consume or ``on_planned_leaf``" in execute_plan.__doc__

    async def test_plan_crawl_then_execute_plan_roundtrip(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]
        filtered = plan.excluding(lambda r: r.url.endswith("/2"))  # type: ignore[union-attr]
        result = await execute_plan(filtered, plugin, None, RunConfig())  # type: ignore[arg-type]
        assert result.leaves_consumed == 2

    async def test_on_progress_fired_for_unexpected_exception_leaves(
        self, top_ref: Ref
    ) -> None:
        """Recorded consume exceptions still count as completed attempts."""

        class _ExplodingSink:
            async def consume(self, ref: object, client: object) -> object:
                raise RuntimeError("unexpected kaboom")

        p = _MockAsyncPlugin([Ref(url="https://demo.example.com/leaf/1")])
        p.sink = _ExplodingSink()
        plan = CrawlPlan(
            record=_make_record(),
            leaves=(Ref(url="https://demo.example.com/leaf/1"),),
            errors=(),
        )
        progress_calls: list[tuple[int, int]] = []
        result = await execute_plan(
            plan,
            p,
            None,  # type: ignore[arg-type]
            RunConfig(),
            on_progress=lambda d, t: progress_calls.append((d, t)),
        )
        assert result.leaves_failed == 1
        assert result.errors == ("ref[0] consume failed: unexpected kaboom",)
        assert len(progress_calls) == 1
        assert progress_calls[0] == (1, 1)

    async def test_on_progress_exception_is_swallowed(
        self, top_ref: Ref, plugin: _MockAsyncPlugin
    ) -> None:
        plan = await plan_crawl(top_ref, plugin, None)  # type: ignore[arg-type]

        def exploding_progress(done: int, total: int) -> None:
            raise RuntimeError("progress bar closed")

        result = await execute_plan(
            plan, plugin, None, RunConfig(), on_progress=exploding_progress  # type: ignore[arg-type]
        )
        assert result.leaves_consumed == 3

    async def test_cancelled_on_progress_propagates_original(self) -> None:
        cancellation = asyncio.CancelledError("cancel progress reporting")

        def cancelled_progress(done: int, total: int) -> None:
            raise cancellation

        leaf_ref = Ref(url="https://demo.example.com/leaf/1")
        plugin = _MockAsyncPlugin([leaf_ref])
        plan = CrawlPlan(record=_make_record(), leaves=(leaf_ref,), errors=())

        with pytest.raises(
            asyncio.CancelledError, match="cancel progress reporting"
        ) as exc_info:
            await execute_plan(
                plan,
                plugin,
                None,  # type: ignore[arg-type]
                RunConfig(),
                on_progress=cancelled_progress,
            )

        assert exc_info.value is cancellation

    def test_on_progress_base_exception_preempts_fatal_consume_error(
        self,
    ) -> None:
        asset_error = AssetDownloadError("asset failed")

        class _FailingSink:
            async def consume(self, ref: object, client: object) -> object:
                raise asset_error

        interruption = KeyboardInterrupt("progress bar died")

        def interrupting_progress(done: int, total: int) -> None:
            raise interruption

        leaf_ref = Ref(url="https://demo.example.com/leaf/1")
        plugin = _MockAsyncPlugin([leaf_ref])
        plugin.sink = _FailingSink()
        plan = CrawlPlan(record=_make_record(), leaves=(leaf_ref,), errors=())

        with pytest.raises(
            KeyboardInterrupt, match="progress bar died"
        ) as exc_info:
            asyncio.run(
                execute_plan(
                    plan,
                    plugin,
                    None,  # type: ignore[arg-type]
                    RunConfig(),
                    on_progress=interrupting_progress,
                )
            )

        assert exc_info.value is interruption
        assert exc_info.value.__context__ is asset_error

    async def test_plan_importable_from_ladon(self) -> None:
        from ladon import execute_plan as _ep
        from ladon import plan_crawl as _pc

        assert _pc is plan_crawl
        assert _ep is execute_plan
