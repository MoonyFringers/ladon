# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
# pyright: reportUnknownLambdaType=false
"""Contract tests for leaf accounting and the terminal record (ADR-017)."""

from __future__ import annotations

import asyncio
import copy
import gc
import inspect
import logging
import pickle
import warnings
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from typing import Any, Literal, cast

import pytest

import ladon
from ladon import (
    AssetDownloadError,
    ChildListUnavailableError,
    CrawlPlan,
    Expansion,
    ExpansionNotReadyError,
    LeafRejected,
    LeafUnavailableError,
    PartialExpansionError,
    PluginRunResult,
    Quarantined,
    Ref,
    RootCounts,
    RootOutcome,
    RootStatus,
    RunConfig,
    RunContext,
    RunResult,
    RunSnapshot,
    RunStatus,
    Sink,
    SyncHttpClientProtocol,
    async_run_crawl,
    async_run_plugin,
    current_run,
    execute_plan,
    execute_plan_sync,
    plan_crawl,
    plan_crawl_sync,
    run_crawl,
    run_plugin,
)
from ladon._accounting import RunState, status_of
from ladon.run import make_identity

_CLIENT = cast(Any, None)
_TOP = Ref("top")
# In source order, relative to the root.
_LEAVES = ("a/1", "a/2", "b/1", "b/2")


def _nothing() -> dict[str, Any]:
    return {}


def _no_calls() -> list[str]:
    return []


@dataclass
class _Adapter:
    """Two expanders: root -> a, b -> a/1, a/2, b/1, b/2.

    ``acts`` says what happens for a ref, and ``callbacks`` what happens in the
    callback of a leaf: an exception is raised, a function is called first, and
    anything else is returned as the record.
    """

    acts: dict[str, Any] = field(default_factory=_nothing)
    callbacks: dict[str, Any] = field(default_factory=_nothing)
    roots: tuple[Ref, ...] = (_TOP,)
    expanded: list[str] = field(default_factory=_no_calls)
    consumed: list[str] = field(default_factory=_no_calls)
    called_back: list[str] = field(default_factory=_no_calls)
    name: str = "accounting"

    @property
    def source(self) -> Any:
        return self

    @property
    def expanders(self) -> Any:
        return (_Level(self, ("a", "b")), _Level(self, ("1", "2")))

    @property
    def sink(self) -> Any:
        return self

    def discover(self, client: object) -> Any:
        if (error := self.acts.get("discover")) is not None:
            raise error
        return self.roots

    def consume(self, ref: Ref, client: object) -> Any:
        self.consumed.append(ref.url)
        return _perform(self.acts.get(ref.url), ref)

    def callback(self, record: Any, other: object) -> Any:
        self.called_back.append(record)
        _perform(self.callbacks.get(record), _TOP)


def _perform(act: Any, ref: Ref) -> Any:
    if callable(act):
        act = act()
    if isinstance(act, BaseException):
        raise act
    return ref.url if act is None else act


async def _perform_async(act: Any, ref: Ref) -> Any:
    return _perform(await cast(Any, act)() if callable(act) else act, ref)


@dataclass(frozen=True)
class _Level:
    owner: _Adapter
    names: tuple[str, ...]

    def expand(self, ref: Ref, client: object) -> Expansion:
        self.owner.expanded.append(ref.url)
        _perform(self.owner.acts.get(ref.url), ref)
        return Expansion(
            record=f"record of {ref.url}",
            child_refs=tuple(Ref(f"{ref.url}/{name}") for name in self.names),
        )


@dataclass(frozen=True)
class _AsyncLevel:
    level: _Level

    async def expand(self, ref: Ref, client: object) -> Expansion:
        return self.level.expand(ref, client)


class _AsyncAdapter(_Adapter):
    @property
    def expanders(self) -> Any:
        return tuple(_AsyncLevel(level) for level in super().expanders)

    async def discover(self, client: object) -> Any:
        return super().discover(client)

    async def consume(self, ref: Ref, client: object) -> Any:
        self.consumed.append(ref.url)
        return await _perform_async(self.acts.get(ref.url), ref)

    async def callback(self, record: Any, other: object) -> Any:
        self.called_back.append(record)
        await _perform_async(self.callbacks.get(record), _TOP)


def _wait(call: Any) -> Any:
    return asyncio.run(call) if inspect.iscoroutine(call) else call


class _Sync:
    adapter: type[_Adapter] = _Adapter
    functions: tuple[Any, ...] = (
        run_crawl,
        run_plugin,
        plan_crawl_sync,
        execute_plan_sync,
    )

    def config(self, leaf_limit: int = 0) -> RunConfig:
        # One at a time, so that sync and async have the same outcomes.
        return RunConfig(leaf_limit=leaf_limit, async_concurrency=1)

    def crawl(self, a: Any, limit: int = 0, **kwargs: Any) -> RunResult:
        config = self.config(limit)
        return _wait(
            self.functions[0](_TOP, a, _CLIENT, config, a.callback, **kwargs)
        )

    def plugin(self, a: Any, limit: int = 0, **kwargs: Any) -> PluginRunResult:
        config = self.config(limit)
        return _wait(
            self.functions[1](a, _CLIENT, config, a.callback, **kwargs)
        )

    def plan(self, a: Any, **kwargs: Any) -> CrawlPlan[Any]:
        return _wait(self.functions[2](_TOP, a, _CLIENT, **kwargs))

    def execute(
        self, plan: CrawlPlan[Any], a: Any, limit: int = 0, **kwargs: Any
    ) -> RunResult:
        config = self.config(limit)
        return _wait(
            self.functions[3](plan, a, _CLIENT, config, a.callback, **kwargs)
        )

    def plan_and_execute(
        self, a: Any, limit: int = 0, **kwargs: Any
    ) -> RunResult:
        return self.execute(self.plan(a), a, limit, **kwargs)


class _Async(_Sync):
    adapter = _AsyncAdapter
    functions = (async_run_crawl, async_run_plugin, plan_crawl, execute_plan)


@pytest.fixture(params=[_Sync, _Async], ids=["sync", "async"])
def api(request: pytest.FixtureRequest) -> _Sync:
    return request.param()


every_way = pytest.mark.parametrize(
    "way", ["crawl", "plugin", "plan_and_execute"]
)


@dataclass
class _Seen:
    """What a run returned or raised, and its record."""

    result: Any
    error: BaseException | None
    record: RunSnapshot


def _observe(call: Callable[..., Any], *args: Any, **kwargs: Any) -> _Seen:
    """Run ``call`` and check the rules that hold for every record."""
    result, error = None, None
    try:
        result = call(*args, **kwargs)
    except BaseException as exc:
        error = exc
    record = cast(Any, result if error is None else error).run_record
    assert isinstance(record, RunSnapshot)
    _check_rules(record)
    assert current_run() is None
    return _Seen(result, error, record)


def _check_rules(record: RunSnapshot) -> None:
    accounted = (
        record.committed
        + record.failed
        + record.callback_failed
        + record.rejected
        + record.quarantined
        + record.deferred
        + record.skipped
    )
    if record.accounting_complete:
        assert record.selected == accounted
    else:
        assert record.selected >= accounted
    assert record.consumed == (
        record.committed + record.callback_failed + record.quarantined
    )
    if record.discovered and record.status is not RunStatus.DISCOVERY_FAILED:
        assert record.discovered == record.roots_started + record.roots_skipped
    if record.expanded is not None:
        assert record.expanded >= record.selected
    assert record.cancel_honoured is False
    assert record.observer_errors == 0


def _counts(record: RunSnapshot) -> RootCounts:
    """The counts of the only root of a run."""
    assert record.roots_started == 1
    names = {f.name for f in fields(RootCounts)} - {"not_ready"}
    return RootCounts(
        not_ready=bool(record.roots_not_ready),
        **{name: getattr(record, name) for name in names},
    )


def _expected(**changes: Any) -> RootCounts:
    zero = dict.fromkeys((f.name for f in fields(RootCounts)), 0)
    values: dict[str, Any] = {
        **zero,
        "not_ready": False,
        "cancel_honoured": False,
        "expanded": 4,
        "selected": 4,
        **changes,
    }
    return RootCounts(**values)


def _leaves(root: str = "top") -> list[str]:
    return [f"{root}/{leaf}" for leaf in _LEAVES]


def test_new_names_are_exported() -> None:
    for name in (
        "LeafOutcome",
        "LeafRejected",
        "Quarantined",
        "RootCounts",
        "RootOutcome",
        "RootStatus",
        "RunSnapshot",
    ):
        assert name in ladon.__all__
        assert name in ladon.run.__all__
    assert [s.value for s in RootStatus] == [
        *(s.value for s in RunStatus),
        "skipped",
    ]


def test_types_survive_copying() -> None:
    rejected = pickle.loads(pickle.dumps(LeafRejected("duplicate")))
    assert rejected.reason == "duplicate"
    assert str(rejected) == "duplicate"
    held = Quarantined(record={"price": -1}, reason="negative price")
    assert copy.deepcopy(held) == held
    assert hash(held) == hash(copy.deepcopy(held))


# ---------------------------------------------------------------------------
# One leaf, every outcome
# ---------------------------------------------------------------------------

_REST_COMMITS = {"committed": 3, "consumed": 3}
_REST_SKIPPED = {"skipped": 3}


@dataclass(frozen=True)
class _Row:
    act: Any
    counts: dict[str, Any]
    status: RunStatus
    callback_error: Exception | None = None
    called_back: bool = False
    stage: str | None = None
    raises: bool = False


_NOT_READY = ExpansionNotReadyError("later")

_ROWS: dict[str, _Row] = {
    "committed": _Row(
        None,
        {"committed": 4, "consumed": 4},
        RunStatus.DONE,
        called_back=True,
    ),
    "callback_failed": _Row(
        None,
        {**_REST_COMMITS, "callback_failed": 1, "consumed": 4},
        RunStatus.PARTIAL,
        callback_error=AssetDownloadError("disk full"),
        called_back=True,
        stage="callback",
    ),
    "quarantined": _Row(
        Quarantined({"price": -1}, "negative price"),
        {**_REST_COMMITS, "quarantined": 1, "consumed": 4},
        RunStatus.DONE,
    ),
    "rejected": _Row(
        LeafRejected("duplicate"),
        {**_REST_COMMITS, "rejected": 1},
        RunStatus.DONE,
    ),
    "deferred": _Row(
        _NOT_READY,
        {**_REST_SKIPPED, "deferred": 1, "not_ready": True},
        RunStatus.NOT_READY,
        raises=True,
    ),
    **{
        type(error).__name__: _Row(
            error,
            {**_REST_SKIPPED, "failed": 1},
            RunStatus.FAILED,
            stage="consume",
            raises=True,
        )
        for error in (
            AssetDownloadError("asset"),
            PartialExpansionError("cut"),
            ChildListUnavailableError("bad"),
        )
    },
    **{
        type(error).__name__: _Row(
            error,
            {**_REST_COMMITS, "failed": 1},
            RunStatus.PARTIAL,
            stage="consume",
        )
        for error in (LeafUnavailableError("gone"), KeyError("price"))
    },
}


@every_way
@pytest.mark.parametrize("row", _ROWS.values(), ids=_ROWS)
def test_each_leaf_outcome(api: _Sync, way: str, row: _Row) -> None:
    first = "top/a/1"
    callbacks = (
        {} if row.callback_error is None else {first: row.callback_error}
    )
    adapter = api.adapter(acts={first: row.act}, callbacks=callbacks)
    seen = _observe(getattr(api, way), adapter)

    assert _counts(seen.record) == _expected(**row.counts)
    assert seen.record.status is row.status
    assert seen.record.accounting_complete is True
    assert (first in adapter.called_back) is row.called_back
    assert adapter.consumed == _leaves()[: 4 - seen.record.skipped]
    assert [f.stage for f in seen.record.failures] == (
        [] if row.stage is None else [row.stage]
    )
    for failure in seen.record.failures:
        assert failure.ref == Ref(first)
        assert failure.branch_isolated is False

    if way == "plugin" and row.act is _NOT_READY:
        assert seen.error is None
    else:
        assert seen.error is (row.act if row.raises else None)
    if seen.error is None and way != "plugin":
        assert seen.result.leaves_consumed == seen.record.consumed
        assert seen.result.committed == seen.record.committed
        assert seen.result.leaves_failed == seen.record.failed
        assert seen.result.record == "record of top"


@every_way
@pytest.mark.parametrize("limit", [1, 3, 9])
@pytest.mark.parametrize("row", _ROWS.values(), ids=_ROWS)
def test_leaf_limit(api: _Sync, way: str, row: _Row, limit: int) -> None:
    callbacks = (
        {} if row.callback_error is None else {"top/a/1": row.callback_error}
    )
    adapter = api.adapter(acts={"top/a/1": row.act}, callbacks=callbacks)
    record = _observe(getattr(api, way), adapter, limit).record

    assert (record.expanded, record.selected) == (4, min(limit, 4))
    outcome = next(
        (
            key
            for key in (
                "callback_failed",
                "quarantined",
                "rejected",
                "deferred",
                "failed",
            )
            if row.counts.get(key)
        ),
        "committed",
    )
    assert getattr(record, outcome) == (
        min(limit, 4) if outcome == "committed" else 1
    )


def test_dead_proxy_is_a_consume_failure(api: _Sync) -> None:
    class Record:
        pass

    record = Record()
    proxy = weakref.proxy(record)
    del record
    adapter = api.adapter()
    original = adapter.consume

    if api.adapter is _Adapter:

        def consume_sync(ref: Ref, client: object) -> Any:
            if ref.url == "top/a/1":
                adapter.consumed.append(ref.url)
                return proxy
            return original(ref, client)

        adapter.consume = consume_sync
    else:

        async def consume_async(ref: Ref, client: object) -> Any:
            if ref.url == "top/a/1":
                adapter.consumed.append(ref.url)
                return proxy
            return await original(ref, client)

        adapter.consume = consume_async
    seen = _observe(api.crawl, adapter)
    assert seen.error is None
    assert seen.record.failed == 1
    assert seen.record.committed == 3
    assert seen.record.accounting_complete is True
    assert adapter.consumed == _leaves()


def test_not_ready_root_releases_leaf_before_next_root(
    api: _Sync, monkeypatch: pytest.MonkeyPatch
) -> None:
    @dataclass
    class LeafRef:
        url: str

    leaf_refs: list[weakref.ReferenceType[LeafRef]] = []
    collected: list[bool] = []
    original = _Level.expand

    def expand(level: _Level, ref: Ref, client: object) -> Expansion:
        if ref.url == "two":
            gc.collect()
            collected.append(leaf_refs[0]() is None)
        result = original(level, ref, client)
        if ref.url == "one/a":
            leaf = LeafRef("one/a/1")
            leaf_refs.append(weakref.ref(leaf))
            return Expansion(
                record=result.record,
                child_refs=(cast(Any, leaf), *result.child_refs[1:]),
            )
        return result

    monkeypatch.setattr(_Level, "expand", expand)

    async def not_ready_async() -> Any:
        return ExpansionNotReadyError("later")

    act = (
        (lambda: ExpansionNotReadyError("later"))
        if api.adapter is _Adapter
        else not_ready_async
    )
    adapter = api.adapter(
        acts={"one/a/1": act},
        roots=(Ref("one"), Ref("two")),
    )
    seen = _observe(api.plugin, adapter)
    assert seen.error is None
    assert collected == [True]
    assert seen.record.roots_not_ready == 1


def test_progress_covers_every_attempt_but_not_skipped_leaves(
    api: _Sync,
) -> None:
    acts = {
        "top/a/1": LeafRejected("duplicate"),
        "top/a/2": Quarantined("x", "check"),
        "top/b/1": _NOT_READY,
    }
    progress: list[tuple[int, int]] = []
    adapter = api.adapter(acts=acts)
    _observe(
        api.plan_and_execute,
        adapter,
        on_progress=lambda done, total: progress.append((done, total)),
    )
    assert progress == [(1, 4), (2, 4), (3, 4)]


@every_way
def test_without_callback_a_returned_leaf_is_committed(
    api: _Sync, way: str
) -> None:
    adapter = api.adapter()
    cast(Any, adapter).callback = None
    assert _observe(getattr(api, way), adapter).record.committed == 4


def test_rejection_is_logged_at_info(
    api: _Sync, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = api.adapter(acts={"top/a/1": LeafRejected("duplicate")})
    with caplog.at_level(logging.INFO, logger="ladon"):
        api.crawl(adapter)
    (log,) = [r for r in caplog.records if "duplicate" in r.getMessage()]
    assert log.levelno == logging.INFO


@every_way
def test_existing_error_fields_are_in_source_order(
    api: _Sync, way: str
) -> None:
    acts = {"top/a/1": KeyError("one"), "top/b/1": KeyError("three")}
    seen = _observe(getattr(api, way), api.adapter(acts=acts))
    result = seen.result.results[0] if way == "plugin" else seen.result
    with pytest.warns(DeprecationWarning):
        assert result.errors == (
            "ref[0] consume failed: 'one'",
            "ref[2] consume failed: 'three'",
        )
    assert result.failures == seen.record.failures


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcomes", "signals", "status"),
    [
        # Row 1 wins over everything.
        (
            {"committed": 1},
            {"fatal": True, "cancelled": True, "roots_not_ready": 1},
            "failed",
        ),
        ({}, {"fatal": True, "discovery": "failed"}, "failed"),
        # Row 2 wins over the counts.
        ({"failed": 2}, {"cancelled": True}, "cancelled"),
        (
            {"deferred": 1},
            {"cancelled": True, "roots_not_ready": 1},
            "cancelled",
        ),
        ({}, {"cancelled": True, "roots_started": 0}, "cancelled"),
        # Rows 3 and 4.
        ({}, {"discovery": "failed", "roots_started": 0}, "discovery_failed"),
        ({}, {"discovery": "empty", "roots_started": 0}, "discovery_empty"),
        # Row 5.
        ({"failed": 2}, {}, "failed"),
        ({"callback_failed": 2}, {}, "failed"),
        ({"failed": 1, "callback_failed": 1, "rejected": 3}, {}, "failed"),
        ({"failed": 1}, {"branch_failures": 1}, "failed"),
        ({"failed": 1}, {"roots_started": 2}, "failed"),
        # Row 6 wins over row 5 when a root is not ready.
        ({"deferred": 1}, {"roots_not_ready": 1}, "not_ready"),
        ({"failed": 1, "deferred": 1}, {"roots_not_ready": 1}, "not_ready"),
        ({}, {"roots_not_ready": 1, "branch_failures": 1}, "not_ready"),
        ({}, {"roots_started": 2, "roots_not_ready": 2}, "not_ready"),
        # Row 7.
        ({"failed": 1, "committed": 1}, {}, "partial"),
        ({"failed": 1, "quarantined": 500}, {}, "partial"),
        ({"callback_failed": 1, "committed": 1}, {}, "partial"),
        ({}, {"branch_failures": 1}, "partial"),
        ({"committed": 1, "deferred": 1}, {"roots_not_ready": 1}, "partial"),
        ({"quarantined": 1, "deferred": 1}, {"roots_not_ready": 1}, "partial"),
        ({}, {"roots_started": 2, "roots_not_ready": 1}, "partial"),
        (
            {"failed": 1},
            {"roots_started": 2, "roots_not_ready": 1},
            "partial",
        ),
        # Row 8.
        ({}, {}, "done"),
        ({}, {"roots_started": 0}, "done"),
        ({"committed": 1, "rejected": 1}, {}, "done"),
        ({"rejected": 2}, {}, "done"),
        ({"quarantined": 2}, {}, "done"),
    ],
)
def test_status_of(
    outcomes: dict[Any, int], signals: dict[str, Any], status: str
) -> None:
    assert status_of(outcomes, **signals) is RunStatus(status)


def test_many_quarantined_and_one_failed_is_partial(api: _Sync) -> None:
    class _Wide(api.adapter):
        @property
        def expanders(self) -> Any:
            level = _Level(self, tuple(str(i) for i in range(501)))
            return (level if api.adapter is _Adapter else _AsyncLevel(level),)

    acts: dict[str, Any] = {
        f"top/{i}": Quarantined(i, "check") for i in range(500)
    }
    adapter = _Wide(acts={**acts, "top/500": LeafUnavailableError("gone")})
    record = _observe(api.crawl, adapter).record
    assert (record.quarantined, record.failed) == (500, 1)
    assert record.status is RunStatus.PARTIAL


@every_way
def test_failed_then_not_ready_is_not_ready(api: _Sync, way: str) -> None:
    acts = {"top/a/1": KeyError("price"), "top/a/2": _NOT_READY}
    record = _observe(getattr(api, way), api.adapter(acts=acts)).record
    assert _counts(record) == _expected(
        failed=1, deferred=1, skipped=2, not_ready=True
    )
    assert record.status is RunStatus.NOT_READY


@every_way
def test_only_rejected_is_done(api: _Sync, way: str) -> None:
    acts = {leaf: LeafRejected("old") for leaf in _leaves()}
    record = _observe(getattr(api, way), api.adapter(acts=acts)).record
    assert _counts(record) == _expected(rejected=4)
    assert record.status is RunStatus.DONE


# ---------------------------------------------------------------------------
# Roots of a plugin run
# ---------------------------------------------------------------------------

_ONE, _TWO, _THREE = (Ref(name) for name in ("one", "two", "three"))
_ROOTS = (_ONE, _TWO, _THREE)


@pytest.mark.parametrize(
    ("acts", "status", "root_record", "expanded", "run_status"),
    [
        ({"two": _NOT_READY}, "not_ready", None, None, "partial"),
        (
            {"two/b": _NOT_READY},
            "not_ready",
            "record of two",
            None,
            "partial",
        ),
        ({"two/a/1": _NOT_READY}, "not_ready", "record of two", 12, "partial"),
        ({"two/b/1": _NOT_READY}, "partial", "record of two", 12, "partial"),
    ],
    ids=["first-expander", "later-expander", "sink", "sink-after-commits"],
)
def test_not_ready_root_does_not_stop_the_others(
    api: _Sync,
    acts: dict[str, Any],
    status: str,
    root_record: str | None,
    expanded: int | None,
    run_status: str,
) -> None:
    acts = {**acts, "three/a/1": KeyError("price")}
    seen = _observe(api.plugin, api.adapter(acts=acts, roots=_ROOTS))
    result, record = seen.result, seen.record

    assert result.top_refs == (_ONE, _THREE)
    assert [r.record for r in result.results] == [
        "record of one",
        "record of three",
    ]
    assert result.roots == (
        RootOutcome(
            index=0, ref=_ONE, status=RootStatus.DONE, record="record of one"
        ),
        RootOutcome(
            index=1, ref=_TWO, status=RootStatus(status), record=root_record
        ),
        RootOutcome(
            index=2,
            ref=_THREE,
            status=RootStatus.PARTIAL,
            record="record of three",
        ),
    )
    assert record.status is RunStatus(run_status)
    assert (record.roots_started, record.roots_not_ready) == (3, 1)
    assert record.expanded == expanded
    # The compatibility totals leave out the root that is not ready.
    assert result.committed == 7
    assert record.committed == 7 + (2 if status == "partial" else 0)
    assert all(r.run_record is record for r in result.results)
    with pytest.warns(DeprecationWarning):
        assert result.errors == ("top_ref[2]: ref[0] consume failed: 'price'",)


def test_all_roots_not_ready(api: _Sync) -> None:
    acts = {ref.url: _NOT_READY for ref in _ROOTS}
    seen = _observe(api.plugin, api.adapter(acts=acts, roots=_ROOTS))
    assert seen.record.status is RunStatus.NOT_READY
    assert seen.record.selected == 0
    assert seen.result.results == ()
    assert len(seen.result.roots) == 3


@pytest.mark.parametrize(
    ("where", "stage", "consumed"),
    [("two", "expand", 4), ("two/b", "expand", 4), ("two/a/2", "consume", 6)],
)
def test_fatal_error_skips_the_remaining_roots(
    api: _Sync, where: str, stage: str, consumed: int
) -> None:
    error = AssetDownloadError("asset")
    adapter = api.adapter(acts={where: error}, roots=_ROOTS)
    seen = _observe(api.plugin, adapter)

    assert seen.error is error
    record = seen.record
    assert record.status is RunStatus.FAILED
    assert record.accounting_complete is True
    assert (record.discovered, record.roots_started, record.roots_skipped) == (
        3,
        2,
        1,
    )
    (failure,) = record.failures
    assert (failure.stage, failure.ref) == (stage, Ref(where))
    assert failure.branch_isolated is False
    assert len(adapter.consumed) == consumed
    assert not any(url.startswith("three") for url in adapter.expanded)


def test_unstarted_roots_are_listed_as_skipped() -> None:
    run = RunState(_Adapter(), make_identity(None))
    run.read(_ROOTS)
    root = run.start_root(_ONE)
    root.record, root.expanded = "one", 0
    result = run.plugin_result()
    assert [(r.index, r.ref, r.status, r.record) for r in result.roots] == [
        (0, _ONE, RootStatus.DONE, "one"),
        (1, _TWO, RootStatus.SKIPPED, None),
        (2, _THREE, RootStatus.SKIPPED, None),
    ]
    assert result.top_refs == (_ONE,)
    assert result.run_record.roots_skipped == 2


def test_failed_discovery_has_no_roots(api: _Sync) -> None:
    adapter = api.adapter(acts={"discover": KeyError("x")}, roots=_ROOTS)
    seen = _observe(api.plugin, adapter)
    assert seen.result.roots == ()
    assert seen.record.roots_skipped == 0
    assert seen.record.expanded == 0


# ---------------------------------------------------------------------------
# Not-ready and fatal errors of a single root
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("where", "expected", "status"),
    [
        ("top", {"expanded": None, "selected": 0}, "not_ready"),
        ("top/b", {"expanded": None, "selected": 0}, "not_ready"),
        ("top/a/1", {"deferred": 1, "skipped": 3}, "not_ready"),
        (
            "top/a/2",
            {"committed": 1, "consumed": 1, "deferred": 1, "skipped": 2},
            "partial",
        ),
    ],
)
def test_crawl_raises_not_ready_with_the_record(
    api: _Sync, where: str, expected: dict[str, Any], status: str
) -> None:
    error = ExpansionNotReadyError("later")
    seen = _observe(api.crawl, api.adapter(acts={where: error}))
    assert seen.error is error
    assert _counts(seen.record) == _expected(not_ready=True, **expected)
    assert seen.record.status is RunStatus(status)
    assert seen.record.failures == ()
    assert seen.record.top_ref == _TOP
    assert seen.record.discovered == 0


def test_branch_failure_is_counted(api: _Sync) -> None:
    acts = {"top/a": PartialExpansionError("cut")}
    seen = _observe(api.crawl, api.adapter(acts=acts))
    assert _counts(seen.record) == _expected(
        expanded=2, selected=2, committed=2, consumed=2, branch_failures=1
    )
    assert seen.record.status is RunStatus.PARTIAL
    assert seen.record.failures == seen.result.failures


def test_error_without_a_readable_message_propagates(api: _Sync) -> None:
    # str() of this raises ValueError: the integer is too long to convert.
    error = KeyError(10**5000)
    seen = _observe(api.crawl, api.adapter(acts={"top": error}))
    assert seen.error is error
    assert seen.record.status == "failed"
    (failure,) = seen.record.failures
    assert failure.exc_type == "KeyError"
    assert failure.stage == "expand"


@dataclass(frozen=True)
class _Frozen(AssetDownloadError):
    reason: str


@every_way
def test_error_that_refuses_attributes_propagates(api: _Sync, way: str) -> None:
    error = _Frozen("asset")
    with pytest.raises(_Frozen) as caught:
        getattr(api, way)(api.adapter(acts={"top/a/1": error}))
    assert caught.value is error
    assert not hasattr(error, "run_record")


@every_way
def test_nested_run_gets_the_outer_record(api: _Sync, way: str) -> None:
    error = AssetDownloadError("asset")
    inner_ids: list[str] = []

    def failed(exc: Any) -> BaseException:
        inner_ids.append(exc.run_record.run_id)
        return exc

    def nested() -> Any:
        try:
            run_crawl(_TOP, inner, _CLIENT, RunConfig())
        except AssetDownloadError as exc:
            return failed(exc)

    async def nested_async() -> Any:
        try:
            await async_run_crawl(_TOP, cast(Any, inner), _CLIENT, RunConfig())
        except AssetDownloadError as exc:
            return failed(exc)

    inner = api.adapter(acts={"top/a/1": error}, name="inner")
    act = nested if api.adapter is _Adapter else nested_async
    seen = _observe(getattr(api, way), api.adapter(acts={"top/a/2": act}))

    assert seen.error is error
    assert seen.record.plugin_name == "accounting"
    assert len(inner_ids) == 1
    assert inner_ids[0] != seen.record.run_id


def test_error_raised_while_logging_keeps_the_partition(api: _Sync) -> None:
    def broken(record: logging.LogRecord) -> bool:
        if "leaf unavailable" in record.getMessage():
            raise RuntimeError("logging setup")
        return True

    loggers = [
        logging.getLogger(f"ladon.{name}")
        for name in ("runner", "async_runner")
    ]
    for logger in loggers:
        logger.addFilter(broken)
    try:
        acts = {"top/a/2": LeafUnavailableError("gone")}
        seen = _observe(api.crawl, api.adapter(acts=acts))
    finally:
        for logger in loggers:
            logger.removeFilter(broken)

    assert isinstance(seen.error, RuntimeError)
    assert _counts(seen.record) == _expected(
        committed=1, consumed=1, failed=1, skipped=2
    )
    assert seen.record.status is RunStatus.FAILED


@pytest.fixture
def failing_log() -> Iterator[list[str]]:
    """Make the runners' log calls with a listed text in them raise."""
    texts: list[str] = []

    def broken(record: logging.LogRecord) -> bool:
        if any(text in record.getMessage() for text in texts):
            raise RuntimeError("logging setup")
        return True

    loggers = [
        logging.getLogger(f"ladon.{name}")
        for name in ("runner", "async_runner")
    ]
    for logger in loggers:
        logger.addFilter(broken)
    yield texts
    for logger in loggers:
        logger.removeFilter(broken)


def test_failing_log_does_not_hide_an_interruption(
    api: _Sync, failing_log: list[str]
) -> None:
    failing_log.append("leaf task did not complete")
    error = KeyboardInterrupt()
    seen = _observe(api.crawl, api.adapter(acts={"top/a/2": error}))

    assert seen.error is error
    assert seen.record.status is RunStatus.CANCELLED
    assert seen.record.accounting_complete is False


def test_failing_log_does_not_hide_a_fatal_error(
    api: _Sync, failing_log: list[str]
) -> None:
    failing_log.append("leaf consume failed")
    error = AssetDownloadError("asset")
    seen = _observe(api.crawl, api.adapter(acts={"top/a/2": error}))

    assert seen.error is error
    assert seen.record.failed == 1


def test_failing_progress_warning_does_not_hide_an_interruption(
    api: _Sync, failing_log: list[str]
) -> None:
    failing_log.append("on_progress callback raised")
    error = KeyboardInterrupt()

    def on_progress(done: int, total: int) -> None:
        raise ValueError("progress")

    seen = _observe(
        api.plan_and_execute,
        api.adapter(acts={"top/a/1": error}),
        on_progress=on_progress,
    )
    assert seen.error is error
    assert seen.record.status is RunStatus.CANCELLED


# ---------------------------------------------------------------------------
# Interruption
# ---------------------------------------------------------------------------


@every_way
@pytest.mark.parametrize("in_callback", [False, True])
def test_keyboard_interrupt(api: _Sync, way: str, in_callback: bool) -> None:
    error = KeyboardInterrupt()
    where = {"top/a/2": error}
    adapter = api.adapter(
        **cast(Any, {"callbacks" if in_callback else "acts": where})
    )
    seen = _observe(getattr(api, way), adapter)

    assert seen.error is error
    assert seen.record.accounting_complete is False
    assert seen.record.status is RunStatus.CANCELLED
    assert _counts(seen.record) == _expected(committed=1, consumed=1, skipped=2)
    assert adapter.consumed == _leaves()[:2]


def test_interrupt_from_progress_keeps_the_outcome(api: _Sync) -> None:
    error = KeyboardInterrupt()

    def on_progress(done: int, total: int) -> None:
        raise error

    adapter = api.adapter()
    seen = _observe(api.plan_and_execute, adapter, on_progress=on_progress)
    assert seen.error is error
    assert seen.record.committed == 1
    assert seen.record.accounting_complete is False
    assert adapter.consumed == ["top/a/1"]


def test_interrupt_after_a_fatal_error_is_failed(api: _Sync) -> None:
    error = KeyboardInterrupt()

    def on_progress(done: int, total: int) -> None:
        raise error

    adapter = api.adapter(acts={"top/a/1": AssetDownloadError("asset")})
    seen = _observe(api.plan_and_execute, adapter, on_progress=on_progress)
    assert seen.error is error
    assert seen.record.status is RunStatus.FAILED
    assert seen.record.failed == 1
    assert seen.record.accounting_complete is False


@pytest.mark.parametrize("where", ["discover", "one", "one/a"])
def test_interrupt_before_the_leaves(api: _Sync, where: str) -> None:
    error = KeyboardInterrupt()
    seen = _observe(
        api.plugin, api.adapter(acts={where: error}, roots=(_ONE, _TWO))
    )
    assert seen.error is error
    assert seen.record.status is RunStatus.CANCELLED
    assert seen.record.selected == 0


@pytest.mark.parametrize("way", ["crawl", "plugin", "plan"])
async def test_external_cancellation(way: str) -> None:
    hanging = asyncio.Event()
    finished: list[str] = []

    async def hang() -> None:
        hanging.set()
        await asyncio.Event().wait()

    async def callback(record: str, other: object) -> None:
        finished.append(record)

    adapter = cast(Any, _AsyncAdapter(acts={"top/a/2": hang}))
    config = RunConfig(async_concurrency=1)
    calls: dict[str, Callable[[], Awaitable[Any]]] = {
        "crawl": lambda: async_run_crawl(
            _TOP, adapter, _CLIENT, config, callback
        ),
        "plugin": lambda: async_run_plugin(adapter, _CLIENT, config, callback),
        "plan": lambda: execute_plan(plan, adapter, _CLIENT, config, callback),
    }
    plan = await plan_crawl(_TOP, adapter, _CLIENT)
    caught: list[Any] = []

    async def caller() -> None:
        try:
            await calls[way]()
        except asyncio.CancelledError as exc:
            assert current_run() is None
            caught.append(exc)

    async with asyncio.timeout(5) as limit:
        task = asyncio.create_task(caller())
        await hanging.wait()
        task.cancel()
        await task
    # ``caller`` keeps a cancellation, the one by the time limit too.
    assert not limit.expired()

    record = caught[0].run_record
    _check_rules(record)
    assert finished == ["top/a/1"]
    assert adapter.consumed == ["top/a/1", "top/a/2"]
    assert record.committed == 1
    assert record.status is RunStatus.CANCELLED
    assert record.accounting_complete is False


# ---------------------------------------------------------------------------
# Async latches
# ---------------------------------------------------------------------------


async def _bounded(call: Awaitable[Any]) -> Any:
    """Await ``call``, so that a broken run fails instead of hanging."""
    # Not wait_for(), which would run ``call`` in a second task.
    async with asyncio.timeout(5):
        return await call


def _async_crawl(acts: dict[str, Any], concurrency: int) -> _Seen:
    config = RunConfig(async_concurrency=concurrency)
    adapter = cast(Any, _AsyncAdapter(acts=acts))
    return _observe(
        lambda: asyncio.run(
            _bounded(async_run_crawl(_TOP, adapter, _CLIENT, config))
        )
    )


def _when_queued(monkeypatch: pytest.MonkeyPatch, count: int) -> asyncio.Event:
    """Return an event set when ``count`` workers wait for the semaphore."""
    queued = asyncio.Event()
    waiting: list[None] = []

    class _Semaphore(asyncio.Semaphore):
        async def acquire(self) -> Literal[True]:
            if self.locked():
                waiting.append(None)
                if len(waiting) == count:
                    # Waking the waiter of the event comes after the
                    # ``acquire`` below has queued this worker.
                    queued.set()
            return await super().acquire()

    monkeypatch.setattr("ladon.async_runner.asyncio.Semaphore", _Semaphore)
    return queued


def _after(
    result: Any, *wait_for: asyncio.Event, then: asyncio.Event | None = None
) -> Callable[[], Awaitable[Any]]:
    """An act that waits for events, sets one, and gives ``result``."""

    async def act() -> Any:
        for event in wait_for:
            await event.wait()
        if then is not None:
            then.set()
        return result

    return act


def test_not_ready_leaf_leaves_the_next_root_running() -> None:
    adapter = _AsyncAdapter(acts={"one/a/1": _NOT_READY}, roots=(_ONE, _TWO))
    record = _observe(_Async().plugin, adapter).record
    assert (record.deferred, record.skipped, record.committed) == (1, 3, 4)
    assert adapter.consumed == ["one/a/1", *_leaves("two")]


def test_several_admitted_leaves_can_be_deferred() -> None:
    first, second = ExpansionNotReadyError("1"), ExpansionNotReadyError("2")
    admitted, raised = asyncio.Event(), asyncio.Event()
    seen = _async_crawl(
        {
            # The second in source order is the first to raise.
            "top/a/1": _after(second, raised),
            "top/a/2": _after(first, admitted, then=raised),
            "top/b/1": _after(None, raised, then=None),
            "top/b/2": _after(None, then=admitted),
        },
        concurrency=4,
    )
    assert seen.error is first
    assert _counts(seen.record) == _expected(
        committed=2, consumed=2, deferred=2, not_ready=True
    )
    assert seen.record.status is RunStatus.PARTIAL


def test_queued_leaves_are_skipped_after_the_soft_latch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The two later leaves wait for a slot when the latch closes.
    queued = _when_queued(monkeypatch, 2)
    raised = asyncio.Event()
    seen = _async_crawl(
        {
            "top/a/1": _after(None, raised),
            "top/a/2": _after(_NOT_READY, queued, then=raised),
        },
        concurrency=2,
    )
    assert _counts(seen.record) == _expected(
        committed=1, consumed=1, deferred=1, skipped=2, not_ready=True
    )


def test_fatal_error_after_the_soft_latch_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The two later leaves wait for a slot when the latch closes.
    queued = _when_queued(monkeypatch, 2)
    fatal = AssetDownloadError("asset")
    raised = asyncio.Event()
    seen = _async_crawl(
        {
            "top/a/1": _after(fatal, raised),
            "top/a/2": _after(_NOT_READY, queued, then=raised),
        },
        concurrency=2,
    )
    assert seen.error is fatal
    record = seen.record
    assert record.status is RunStatus.FAILED
    assert (record.failed, record.deferred, record.roots_not_ready) == (1, 1, 1)
    assert record.skipped == 2


def test_first_fatal_error_in_time_wins() -> None:
    early, late = AssetDownloadError("early"), AssetDownloadError("late")
    admitted, raised = asyncio.Event(), asyncio.Event()
    seen = _async_crawl(
        {
            "top/a/1": _after(late, raised, then=None),
            "top/a/2": _after(early, admitted, then=raised),
            "top/b/1": _after(None, then=admitted),
        },
        concurrency=3,
    )
    assert seen.error is early
    assert seen.record.failed == 2
    # In the order in which they were caught.
    assert [f.message for f in seen.record.failures] == ["early", "late"]


def test_interruption_wins_over_an_earlier_fatal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The two later leaves wait for a slot when the latch closes.
    queued = _when_queued(monkeypatch, 2)
    stop = KeyboardInterrupt()
    raised = asyncio.Event()
    seen = _async_crawl(
        {
            "top/a/1": _after(stop, raised),
            "top/a/2": _after(AssetDownloadError("asset"), queued, then=raised),
        },
        concurrency=2,
    )
    assert seen.error is stop
    assert seen.record.status is RunStatus.FAILED
    assert seen.record.accounting_complete is False
    assert (seen.record.failed, seen.record.skipped) == (1, 2)


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("context", [None, RunContext(run_id="r")])
def test_plan_keeps_top_ref_and_expanded(
    api: _Sync, context: RunContext | None
) -> None:
    adapter = api.adapter()
    plan = api.plan(adapter, context=context)
    assert (plan.top_ref, plan.expanded) == (_TOP, 4)

    filtered = plan.excluding(lambda ref: ref.url == "top/a/1").limited_to(2)
    assert (filtered.top_ref, filtered.expanded) == (_TOP, 4)

    record = _observe(api.execute, filtered, adapter, 1).record
    assert _counts(record) == _expected(selected=1, committed=1, consumed=1)
    assert record.top_ref == _TOP


def test_plan_made_by_hand_has_unknown_expansion(api: _Sync) -> None:
    plan = CrawlPlan(record="top", leaves=(Ref("x"),), errors=("old",))
    record = _observe(api.execute, plan, api.adapter()).record
    assert _counts(record) == _expected(
        expanded=None, selected=1, committed=1, consumed=1, branch_failures=1
    )
    assert record.top_ref is None
    assert record.status is RunStatus.PARTIAL
    assert record.failures[0].ts == record.started_at


def test_plan_with_added_leaves_has_unknown_expansion(api: _Sync) -> None:
    adapter = api.adapter()
    plan = api.plan(adapter)
    changed = replace(plan, leaves=(*plan.leaves, Ref("extra")))
    record = _observe(api.execute, changed, adapter).record
    assert _counts(record) == _expected(
        expanded=None, selected=5, committed=5, consumed=5
    )


def test_contextual_plan_starts_when_planning_does(api: _Sync) -> None:
    adapter = api.adapter()
    before = datetime.now(UTC)
    plan = api.plan(adapter, context=RunContext())
    planned = datetime.now(UTC)
    record = _observe(api.execute, plan.limited_to(1), adapter).record
    assert before <= record.started_at <= planned <= record.finished_at

    fresh = _observe(api.execute, api.plan(adapter), adapter).record
    assert fresh.started_at >= planned


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ExpansionNotReadyError("later"), "not_ready"),
        (KeyError("x"), "failed"),
        (KeyboardInterrupt(), "cancelled"),
    ],
)
@pytest.mark.parametrize("where", ["top", "top/b"])
def test_contextual_planning_that_raises_has_a_record(
    api: _Sync, error: BaseException, status: str, where: str
) -> None:
    adapter = api.adapter(acts={where: error})
    seen = _observe(api.plan, adapter, context=RunContext(run_id="r"))
    assert seen.error is error
    record = seen.record
    assert record.run_id == "r"
    assert record.status is RunStatus(status)
    assert (record.roots_started, record.expanded) == (1, None)
    assert record.top_ref == _TOP


def test_planning_without_context_has_no_record(api: _Sync) -> None:
    not_ready = ExpansionNotReadyError("later")
    with pytest.raises(ExpansionNotReadyError) as caught:
        api.plan(api.adapter(acts={"top/b": not_ready}))
    assert caught.value is not_ready
    assert not_ready.run_record is None

    other = KeyError("x")
    with pytest.raises(KeyError):
        api.plan(api.adapter(acts={"top": other}))
    assert not hasattr(other, "run_record")


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def test_record_is_required_and_not_compared(api: _Sync) -> None:
    first, second = api.crawl(api.adapter()), api.crawl(api.adapter())
    assert first.run_record.run_id != second.run_record.run_id
    assert first == second
    with pytest.raises(TypeError, match="run_record"):
        cast(Any, RunResult)("top", 1, 1, 0, ())
    with pytest.raises(TypeError, match="roots"):
        cast(Any, PluginRunResult)(
            (), (), 0, 0, 0, (), run_record=first.run_record
        )


@pytest.mark.parametrize("way", ["crawl", "plugin"])
def test_leaves_persisted_warns_once_at_the_caller(
    api: _Sync, way: str
) -> None:
    result = getattr(api, way)(api.adapter())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = cast(Any, inspect.currentframe()).f_lineno + 1
        assert result.leaves_persisted == 4
    assert [w.category for w in caught] == [DeprecationWarning]
    assert (caught[0].filename, caught[0].lineno) == (__file__, line)


def test_ladon_does_not_read_leaves_persisted(api: _Sync) -> None:
    adapter = api.adapter(roots=_ROOTS)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        api.crawl(adapter)
        api.plan_and_execute(adapter)
        result = api.plugin(adapter)
        assert replace(result) == result
        assert repr(result)


# ---------------------------------------------------------------------------
# Typing: a sink that never quarantines still conforms, and one that does
# ---------------------------------------------------------------------------


class _PlainSink:
    def consume(self, ref: Ref, client: SyncHttpClientProtocol) -> str:
        return ref.url


class _QuarantiningSink:
    def consume(
        self, ref: Ref, client: SyncHttpClientProtocol
    ) -> str | Quarantined[str]:
        return Quarantined(ref.url, "check")


def test_sinks_conform() -> None:
    sinks: list[Sink[Ref, str]] = [_PlainSink(), _QuarantiningSink()]
    assert Counter(
        type(sink.consume(_TOP, _CLIENT)) for sink in sinks
    ) == Counter([str, Quarantined])
