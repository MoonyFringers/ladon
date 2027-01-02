# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
# pyright: reportUnknownLambdaType=false
"""Contract tests for the events of a run (ADR-017, parts 3, 4, 11 to 14).

Every run goes through ``_check()``, which rebuilds the run record from the
events alone and compares it with the one the caller gets.
"""

from __future__ import annotations

import asyncio
import functools
import gc
import inspect
import logging
import re
import weakref
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast, get_args

import pytest
from typing_extensions import assert_type

import ladon
from ladon import (
    AssetDownloadError,
    CancellationToken,
    CrawlPlan,
    EmptyDiscovery,
    Expansion,
    ExpansionNotReadyError,
    LeafContext,
    LeafFinishedEvent,
    LeafOutcome,
    LeafRejected,
    PartialExpansionError,
    PlanAlreadyExecutedError,
    Quarantined,
    Ref,
    RootCounts,
    RunConfig,
    RunContext,
    RunCounts,
    RunEvent,
    RunFinishedEvent,
    RunIdentity,
    RunObserver,
    RunSnapshot,
    RunStatus,
)
from ladon import _accounting as accounting
from ladon import (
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
from ladon._accounting import RootState, RunState, status_of
from ladon.run import make_identity
from ladon.runner import LeafPhase

_CLIENT = cast(Any, None)
_TOP = Ref("top")
_TIMEOUT = 5
_LEAVES = ["top/a/1", "top/a/2", "top/b/1", "top/b/2"]


# ---------------------------------------------------------------------------
# Adapters and observer
# ---------------------------------------------------------------------------


def _perform(act: Any, default: Any) -> Any:
    """Raise, return or call what a test wants to happen at some point."""
    if callable(act) and not isinstance(act, BaseException):
        act = act()
    if isinstance(act, BaseException):
        raise act
    return default if act is None else act


@dataclass
class _Adapter:
    """root -> a, b -> a/1, a/2, b/1, b/2.

    ``acts`` has what happens at ``"discover"``, at a ref's URL, and at
    ``"callback <URL>"``.
    """

    acts: dict[str, Any] = field(default_factory=dict[str, Any])
    roots: Sequence[Ref] = (_TOP,)
    consumed: list[str] = field(default_factory=list[str])
    leaves: dict[tuple[str, str], LeafContext | None] = field(
        default_factory=dict[tuple[str, str], LeafContext | None]
    )
    name: str = "events"
    version: str = "1.2"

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
        return _perform(self.acts.get("discover"), self.roots)

    def consume(self, ref: Ref, client: object) -> Any:
        self.consumed.append(ref.url)
        self.leaves["consume", ref.url] = current_leaf()
        return _perform(self.acts.get(ref.url), f"record of {ref.url}")

    def callback(self, record: Any, other: object) -> Any:
        url = str(record).removeprefix("record of ")
        self.leaves["callback", url] = current_leaf()
        _perform(self.acts.get(f"callback {url}"), None)


@dataclass(frozen=True)
class _Level:
    owner: _Adapter
    names: tuple[str, ...]

    def expand(self, ref: Ref, client: object) -> Expansion:
        _perform(self.owner.acts.get(ref.url), None)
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
        result = super().consume(ref, client)
        return await result if inspect.isawaitable(result) else result

    async def callback(self, record: Any, other: object) -> Any:
        super().callback(record, other)


@dataclass
class _Observer:
    """Keeps the events; ``act`` may raise instead of an ordinary observer."""

    act: Callable[[Any], object] = lambda event: None
    events: list[Any] = field(default_factory=list[Any])
    runs: list[RunIdentity | None] = field(
        default_factory=list[RunIdentity | None]
    )
    leaves: list[LeafContext | None] = field(
        default_factory=list[LeafContext | None]
    )
    errors: int = 0

    def on_event(self, event: RunEvent) -> None:
        self.events.append(event)
        self.runs.append(current_run())
        self.leaves.append(current_leaf())
        try:
            self.act(event)
        except Exception:
            self.errors += 1
            raise

    @property
    def types(self) -> list[str]:
        return [event.type for event in self.events]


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

    def run(
        self,
        way: str,
        adapter: _Adapter,
        observer: _Observer | None = None,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        derive: Callable[[CrawlPlan[Any]], CrawlPlan[Any]] = lambda plan: plan,
        cancel: CancellationToken | None = None,
        **config: Any,
    ) -> Any:
        """Run one of ``_WAYS``, one leaf at a time unless told otherwise.

        The way ``"planning"`` is only the first half of ``"contextual"``.
        """
        crawl, plugin, plan_crawl, execute = self.functions
        a = cast(Any, adapter)
        settings = RunConfig(**{"async_concurrency": 1, **config})
        rest = (_CLIENT, settings, a.callback)
        context = RunContext(
            run_id="mine",
            labels={"env": "test"},
            observer=observer,
            cancel=cancel,
        )
        if way == "crawl":
            return _wait(crawl(_TOP, a, *rest, context=context))
        if way == "plugin":
            return _wait(plugin(a, *rest, context=context))
        bound = {"context": context}
        if way == "planning":
            return _wait(plan_crawl(_TOP, a, _CLIENT, **bound))
        early, late = (bound, {}) if way == "contextual" else ({}, bound)
        plan = derive(_wait(plan_crawl(_TOP, a, _CLIENT, **early)))
        return _wait(execute(plan, a, *rest, on_progress, **late))


class _Async(_Sync):
    adapter = _AsyncAdapter
    functions = (async_run_crawl, async_run_plugin, plan_crawl, execute_plan)


@pytest.fixture(params=[_Sync, _Async], ids=["sync", "async"])
def api(request: pytest.FixtureRequest) -> _Sync:
    return request.param()


_WAYS = ["crawl", "plugin", "contextual", "context-free"]
every_way = pytest.mark.parametrize("way", _WAYS)
both_plans = pytest.mark.parametrize("way", _WAYS[2:])


# ---------------------------------------------------------------------------
# What holds for the events of every run
# ---------------------------------------------------------------------------

_LETTERS = {
    "run_started": "S",
    "discovery_completed": "D",
    "discovery_failed": "X",
    "root_started": "R",
    "failure": "f",
    "planning_completed": "P",
    "leaf_phase_started": "L",
    "leaf_finished": "l",
    "progress": "p",
    "root_finished": "r",
    "run_finished": "E",
}
# The sequences of ADR-017 part 13. ``P`` and ``D`` are mandatory where they
# apply; the tests of whole sequences check that.
_ORDER = re.compile(r"S[DX]?(Rf*P?(L(f?lp?)*)?r)*E")
_SUMMED = [
    f.name
    for f in fields(RootCounts)
    if f.name not in ("not_ready", "cancel_honoured")
]
_FATAL = ("AssetDownloadError", "PartialExpansionError")


@dataclass
class _Rebuilt:
    """A run as its events tell it."""

    values: dict[str, Any] = field(
        default_factory=lambda: {
            "discovered": 0,
            "roots_started": 0,
            "roots_not_ready": 0,
            "roots_skipped": 0,
            "failures": (),
            "cancel_honoured": False,
        }
    )
    roots: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    discovery: Any = None
    fatal: bool = False

    def add(self, event: Any) -> None:
        values = self.values
        root: Any = self.roots[-1] if self.roots else None
        if event.type == "run_started":
            for name in (
                "plugin_name",
                "adapter_version",
                "ladon_version",
                "top_ref",
                "started_at",
            ):
                values[name] = getattr(event, name)
            values.update(vars(event.identity))
        elif event.type.startswith("discovery"):
            values["discovered"] = event.roots
            if event.type == "discovery_failed":
                self.discovery = "failed"
                values["failures"] = (event.failure,)
            elif event.outcome == "empty_unexplained":
                self.discovery = "empty"
        elif event.type == "root_started":
            values["roots_started"] += 1
            assert event.root_index == len(self.roots)
            self.roots.append(dict.fromkeys(_SUMMED, 0))
        elif event.type == "planning_completed":
            root["expanded"] = event.expanded
        elif event.type == "leaf_phase_started":
            root["expanded"] = event.expanded
            root["selected"] = event.selected
        elif event.type == "failure":
            values["failures"] += (event.failure,)
            if event.branch_isolated:
                root["branch_failures"] += 1
            elif event.failure.stage == "expand":
                self.fatal = True
            elif event.failure.stage == "consume":
                self.fatal |= event.failure.exc_type in _FATAL
        elif event.type == "leaf_finished":
            root[event.outcome] += 1
            if event.outcome in ("committed", "callback_failed", "quarantined"):
                root["consumed"] += 1
        elif event.type == "root_finished":
            counts = vars(event.counts)
            if root["selected"] == 0:
                # Without a leaf phase, only this event has it.
                root["expanded"] = event.counts.expanded
            assert {name: counts[name] for name in _SUMMED} == root
            assert event.root_index == len(self.roots) - 1
            values["roots_not_ready"] += event.counts.not_ready
            values["cancel_honoured"] |= event.counts.cancel_honoured
        elif event.type == "run_finished":
            # A stop outside a root is told only here.
            values["cancel_honoured"] |= event.record.cancel_honoured

    def summed(self) -> dict[str, Any]:
        sums: dict[str, Any] = {}
        for name in _SUMMED:
            counts = [root[name] for root in self.roots]
            sums[name] = None if None in counts else sum(counts)
        return sums


def _check(observer: _Observer, record: RunSnapshot) -> None:
    """Check everything that the events of any finished run guarantee."""
    events = observer.events
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert {event.schema for event in events} == {"ladon.run/1"}
    assert {event.run_id for event in events} == {record.run_id}
    assert {run and run.run_id for run in observer.runs} == {record.run_id}
    assert all(leaf is None for leaf in observer.leaves)
    times = [event.emitted_at for event in events]
    assert all(time.utcoffset() == timedelta(0) for time in times)
    assert times == sorted(times)
    order = "".join(_LETTERS[event.type] for event in events)
    assert _ORDER.fullmatch(order), order

    rebuilt = _Rebuilt()
    last: dict[str, Any] = {}
    for before, event in zip([None, *events], events, strict=False):
        if event.type == "progress":
            counts = dict(vars(event.counts))
            assert counts.pop("observer_errors") <= observer.errors
            so_far = {**rebuilt.values, **rebuilt.summed()}
            assert counts == {name: so_far[name] for name in counts}
            for name, count in counts.items():
                before_it = last.get(name)
                assert None in (before_it, count) or count >= before_it
            last = counts
        elif event.type == "leaf_finished":
            _check_leaf(before, event)
        rebuilt.add(event)

    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.record is record
    values = {**rebuilt.values, **rebuilt.summed()}
    if rebuilt.discovery is None and record.discovered:
        values["roots_skipped"] = values["discovered"] - values["roots_started"]
    unchecked = {
        "status",
        "accounting_complete",
        "finished_at",
        "observer_errors",
    }
    assert values == {
        name: value
        for name, value in vars(record).items()
        if name not in unchecked
    }
    assert times[0] >= record.started_at
    assert record.finished_at <= times[-1]
    outcomes = sum(values[name] for name in get_args(LeafOutcome))
    if record.accounting_complete:
        assert outcomes == record.selected
    else:
        assert outcomes <= record.selected


def _check_leaf(before: Any, event: LeafFinishedEvent) -> None:
    failed = event.outcome in ("failed", "callback_failed")
    assert failed == (
        before.type == "failure" and before.leaf_index == event.leaf_index
    )
    if failed:
        assert before.root_index == event.root_index
        assert before.failure.ref is event.ref
        stage = "consume" if event.outcome == "failed" else "callback"
        assert before.failure.stage == stage
    assert (event.reason is not None) == (
        event.outcome in ("rejected", "quarantined")
    )
    assert (event.record is not None) == (
        event.outcome in ("committed", "callback_failed", "quarantined")
    )
    ctx = event.ctx
    assert (ctx is None) == (event.outcome == "skipped")
    if ctx is not None:
        assert ctx.ref is event.ref
        assert (ctx.root_index, ctx.leaf_index) == (
            event.root_index,
            event.leaf_index,
        )
        assert ctx.consume_ms is not None and ctx.consume_ms >= 0
        if event.outcome == "callback_failed":
            assert ctx.callback_ms is not None
        elif event.outcome != "committed":
            assert ctx.callback_ms is None


@dataclass
class _Seen:
    result: Any
    error: BaseException | None
    record: RunSnapshot
    events: list[Any]
    types: list[str]


def _observe(call: Callable[..., Any], *args: Any, **kwargs: Any) -> _Seen:
    """Run ``call``, whose last argument is the observer, and check it."""
    observer = cast(_Observer, args[-1])
    result, error = None, None
    try:
        result = call(*args, **kwargs)
    except BaseException as exc:
        error = exc
    record = cast(Any, result if error is None else error).run_record
    _check(observer, record)
    assert current_run() is None
    for part in getattr(result, "results", ()):
        assert part.run_record is record
    if result is not None and hasattr(result, "roots"):
        ended = [e for e in observer.events if e.type == "root_finished"]
        told = [(e.root_index, e.ref, e.status.value) for e in ended]
        roots = [(r.index, r.ref, r.status.value) for r in result.roots]
        assert roots[: len(told)] == told
        skipped = [status for _, _, status in roots[len(told) :]]
        assert skipped == ["skipped"] * record.roots_skipped
    return _Seen(result, error, record, observer.events, observer.types)


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


def _event_classes() -> tuple[type, ...]:
    return get_args(RunEvent)


def test_names_are_exported() -> None:
    names = [cls.__name__ for cls in _event_classes()]
    for name in (*names, "RunCounts", "RunEvent", "RunObserver"):
        assert name in ladon.__all__
        assert name in ladon.run.__all__


def test_event_classes() -> None:
    types: list[str] = []
    for cls in _event_classes():
        by_name = {f.name: f for f in fields(cls)}
        assert all(f.kw_only for f in by_name.values())
        assert cast(Any, cls).__dataclass_params__.frozen
        assert not by_name["type"].init and not by_name["schema"].init
        event_type = str(by_name["type"].default)
        camel = "".join(part.title() for part in event_type.split("_"))
        assert cls.__name__ == f"{camel}Event"
        types.append(event_type)
    assert sorted(types) == sorted(_LETTERS)


def test_run_counts_has_the_count_fields_of_the_record() -> None:
    names = [f.name for f in fields(RunSnapshot)]
    first, last = names.index("discovered"), names.index("branch_failures")
    assert [f.name for f in fields(RunCounts)] == [
        *names[first : last + 1],
        "observer_errors",
    ]


def _narrowed(event: RunEvent) -> LeafOutcome | None:
    """Only has to pass the type check."""
    if event.type == "leaf_finished":
        assert_type(event, LeafFinishedEvent)
        return event.outcome
    if event.type == "run_finished":
        assert_type(event.record, RunSnapshot)
    return None


class _TypedObserver:
    def on_event(self, event: RunEvent) -> None:
        _narrowed(event)


def test_type_narrows_an_event(api: _Sync) -> None:
    observer: RunObserver = _TypedObserver()
    assert RunContext(observer=observer).observer is observer
    events = _observe(api.run, "crawl", api.adapter(), _Observer()).events
    assert [o for o in map(_narrowed, events) if o] == ["committed"] * 4


def test_events_are_hashable_with_unhashable_refs() -> None:
    event = LeafFinishedEvent(
        run_id="r",
        seq=1,
        emitted_at=datetime.now(UTC),
        root_index=0,
        leaf_index=0,
        ref=[],
        outcome="skipped",
        ctx=None,
        record={},
        reason=None,
    )
    hash(event)  # Must not raise.


def test_context_with_an_observer() -> None:
    @dataclass
    class Unhashable:
        def on_event(self, event: RunEvent) -> None: ...

    observer = Unhashable()
    context = RunContext(run_id="r", observer=observer)
    assert fields(RunContext)[-2].name == "observer"
    hash(context)  # Must not raise.
    assert context == RunContext(run_id="r", observer=observer)
    assert context != RunContext(run_id="r")
    assert replace(context, attempt=2).observer is observer
    assert not hasattr(make_identity(context), "observer")


async def _async_function(event: Any) -> None: ...


class _AsyncMethod:
    async def on_event(self, event: Any) -> None: ...


class _AsyncCall:
    async def __call__(self, event: Any) -> None: ...


@pytest.mark.parametrize(
    "observer",
    [
        _AsyncMethod(),
        SimpleNamespace(on_event=_async_function),
        SimpleNamespace(on_event=functools.partial(_async_function)),
        SimpleNamespace(on_event=functools.partial(_AsyncCall())),
        SimpleNamespace(on_event=_AsyncCall()),
    ],
)
def test_async_observer_is_refused(observer: Any) -> None:
    with pytest.raises(TypeError, match="observer.on_event must be a sync"):
        RunContext(observer=observer)


@pytest.mark.parametrize(
    "name", ["heartbeat_interval_s", "heartbeat_every_leaves"]
)
@pytest.mark.parametrize("value", [0, -1, float("nan")])
def test_heartbeat_thresholds_must_be_positive(name: str, value: Any) -> None:
    with pytest.raises(ValueError, match=name):
        RunConfig(**{name: value})
    assert getattr(RunConfig(**cast(Any, {name: None})), name) is None


# ---------------------------------------------------------------------------
# Every status and outcome, with and without an observer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Case:
    acts: dict[str, Any]
    status: str
    raises: type[BaseException] | None = None
    # A plugin run goes on after a root that is not ready.
    plugin_returns: bool = False


def _not_ready() -> Exception:
    return ExpansionNotReadyError("later")


def _asset() -> Exception:
    return AssetDownloadError("asset")


def _key_error() -> Exception:
    return KeyError("price")


_NOT_READY = (ExpansionNotReadyError, True)

_CASES: dict[str, _Case] = {
    "committed": _Case({}, "done"),
    "failed": _Case({"top/a/2": _key_error}, "partial"),
    "all failed": _Case(dict.fromkeys(_LEAVES, _key_error), "failed"),
    "callback failed": _Case({"callback top/a/1": _asset}, "partial"),
    "rejected": _Case({"top/a/1": lambda: LeafRejected("old")}, "done"),
    "quarantined": _Case(
        {"top/b/1": Quarantined({"price": -1}, "check")}, "done"
    ),
    "deferred": _Case({"top/a/1": _not_ready}, "not_ready", *_NOT_READY),
    "deferred later": _Case({"top/b/1": _not_ready}, "partial", *_NOT_READY),
    "fatal leaf": _Case({"top/a/2": _asset}, "failed", AssetDownloadError),
    "branch": _Case({"top/a": lambda: PartialExpansionError("cut")}, "partial"),
    "branch and leaf": _Case(
        {
            "top/a": lambda: PartialExpansionError("cut"),
            "top/b/1": _key_error,
            "callback top/b/2": _key_error,
        },
        "failed",
    ),
    "first expander": _Case({"top": _key_error}, "failed", KeyError),
    "later expander": _Case(
        {"top/a": lambda: PartialExpansionError("cut"), "top/b": _key_error},
        "failed",
        KeyError,
    ),
    "not ready": _Case({"top": _not_ready}, "not_ready", *_NOT_READY),
    "later not ready": _Case({"top/b": _not_ready}, "not_ready", *_NOT_READY),
    "interrupted sink": _Case(
        {"top/a/2": KeyboardInterrupt}, "cancelled", KeyboardInterrupt
    ),
    "interrupted callback": _Case(
        {"callback top/a/2": KeyboardInterrupt}, "cancelled", KeyboardInterrupt
    ),
    "interrupted expander": _Case(
        {"top/b": KeyboardInterrupt}, "cancelled", KeyboardInterrupt
    ),
}
_IN_EXPANSION = ("expander", "not ready")
_PER_RUN = ("started_at", "finished_at", "observer_errors")


def _facts(record: RunSnapshot) -> dict[str, Any]:
    return {k: v for k, v in vars(record).items() if k not in _PER_RUN}


def _raise_value_error(event: Any) -> None:
    raise ValueError(event.type)


@pytest.mark.parametrize("limit", [0, 1, 3, 9])
@pytest.mark.parametrize(
    ("way", "case"),
    [
        pytest.param(way, case, id=f"{way}-{name}")
        for way in _WAYS
        for name, case in _CASES.items()
        # Planning without a context is not a run, and has no record.
        if way != "context-free" or not name.endswith(_IN_EXPANSION)
    ],
)
def test_events_rebuild_the_record_and_change_nothing(
    api: _Sync,
    way: str,
    case: _Case,
    limit: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config: dict[str, Any] = {"leaf_limit": limit, "heartbeat_every_leaves": 2}
    plain_adapter = api.adapter(acts=case.acts)
    plain: Any = None
    plain_error: BaseException | None = None
    caplog.set_level(logging.DEBUG, logger="ladon")
    try:
        plain = api.run(way, plain_adapter, **config)
    except BaseException as exc:
        plain_error = exc
    plain_record = cast(Any, plain if plain_error is None else plain_error)
    plain_logs = [r.getMessage() for r in caplog.records]
    assert plain_record.run_record.observer_errors == 0

    seen = _observe(
        api.run, way, api.adapter(acts=case.acts), _Observer(), **config
    )

    caplog.clear()
    loud = _Observer(_raise_value_error)
    raising_adapter = api.adapter(acts=case.acts)
    raising = _observe(api.run, way, raising_adapter, loud, **config)
    raising_logs = [r for r in caplog.records if "observer" in r.getMessage()]

    for run in (seen, raising):
        facts, expected = _facts(run.record), _facts(plain_record.run_record)
        assert facts == expected
        assert run.result == plain
        assert type(run.error) is type(plain_error)
    assert raising_adapter.consumed == plain_adapter.consumed
    assert raising.types == seen.types
    assert seen.record.observer_errors == 0
    assert raising.record.observer_errors == len(raising.events) - 1
    # One warning per type, and no other change in the log.
    warned = Counter(r.__dict__["event_type"] for r in raising_logs)
    assert warned == Counter(set(raising.types))
    assert {r.__dict__["run_id"] for r in raising_logs} == {"mine"}
    assert plain_logs == [
        r.getMessage() for r in caplog.records if r not in raising_logs
    ]

    if limit == 0:
        assert seen.record.status == case.status
        returns = way == "plugin" and case.plugin_returns
        expected_error = type(None) if returns else case.raises or type(None)
        assert type(seen.error) is expected_error
        ended = [e for e in seen.events if e.type == "root_finished"]
        assert [e.status for e in ended] == [case.status]
    _check_status(seen)


def _check_status(seen: _Seen) -> None:
    rebuilt = _Rebuilt()
    for event in seen.events:
        rebuilt.add(event)
    values = {**rebuilt.values, **rebuilt.summed()}
    assert seen.record.status is status_of(
        cast(Any, values),
        fatal=rebuilt.fatal,
        cancelled=(
            values["cancel_honoured"] or not seen.record.accounting_complete
        ),
        discovery=rebuilt.discovery,
        roots_started=values["roots_started"],
        roots_not_ready=values["roots_not_ready"],
        branch_failures=values["branch_failures"],
    )


def _two_then_error() -> Any:
    yield Ref("one")
    yield Ref("two")
    raise KeyError("page 2")


@pytest.mark.parametrize(
    ("found", "event", "status"),
    [
        (
            lambda: EmptyDiscovery("holiday"),
            ("discovery_completed", 0, "empty_intentional", "holiday"),
            "done",
        ),
        (
            tuple[Ref](),
            ("discovery_completed", 0, "empty_unexplained", None),
            "discovery_empty",
        ),
        (_two_then_error, ("discovery_failed", 2), "discovery_failed"),
        (_key_error, ("discovery_failed", 0), "discovery_failed"),
    ],
)
def test_discovery_without_roots(
    api: _Sync, found: Any, event: tuple[Any, ...], status: str
) -> None:
    adapter = api.adapter(acts={"discover": found})
    seen = _observe(api.run, "plugin", adapter, _Observer())
    assert seen.types == ["run_started", event[0], "run_finished"]
    told = seen.events[1]
    assert told.roots == event[1]
    if event[0] == "discovery_completed":
        assert (told.outcome, told.reason) == event[2:]
    else:
        assert told.failure is seen.record.failures[0]
        assert told.failure.stage == "discover"
    assert seen.record.status == status
    _check_status(seen)


def test_interrupted_discovery(api: _Sync) -> None:
    adapter = api.adapter(acts={"discover": KeyboardInterrupt})
    seen = _observe(api.run, "plugin", adapter, _Observer())
    assert seen.types == ["run_started", "run_finished"]
    assert seen.record.status is RunStatus.CANCELLED


_ROOTS = (Ref("one"), Ref("two"), Ref("three"))


@pytest.mark.parametrize(
    ("acts", "statuses", "skipped"),
    [
        ({"one/a/1": _key_error}, ["partial", "done", "done"], 0),
        ({"two/b/1": _not_ready}, ["done", "partial", "done"], 0),
        ({"two": _not_ready}, ["done", "not_ready", "done"], 0),
        ({"two/a/1": _asset}, ["done", "failed"], 1),
        ({"one/a": KeyboardInterrupt}, ["cancelled"], 2),
    ],
)
def test_several_roots(
    api: _Sync, acts: dict[str, Any], statuses: list[str], skipped: int
) -> None:
    adapter = api.adapter(acts=acts, roots=_ROOTS)
    seen = _observe(
        api.run, "plugin", adapter, _Observer(), heartbeat_every_leaves=1
    )
    ended = [e for e in seen.events if e.type == "root_finished"]
    assert [e.status for e in ended] == statuses
    assert [e.ref for e in ended] == list(_ROOTS[: len(ended)])
    assert seen.record.roots_skipped == skipped
    # Unknown until the end.
    counts = [e.counts for e in seen.events if e.type == "progress"]
    assert all(c.roots_skipped == 0 for c in counts)
    _check_status(seen)


# ---------------------------------------------------------------------------
# Whole sequences (ADR-017, part 13)
# ---------------------------------------------------------------------------

_BRANCH = {"top/a": lambda: PartialExpansionError("cut"), "top/b/1": _key_error}
_LEAF_PHASE = ["leaf_phase_started", "failure"] + ["leaf_finished"] * 2
_END = ["root_finished", "run_finished"]


@pytest.mark.parametrize(
    ("way", "before"),
    [
        ("crawl", ["run_started", "root_started", "failure"]),
        (
            "plugin",
            ["run_started", "discovery_completed", "root_started", "failure"],
        ),
        (
            "contextual",
            ["run_started", "root_started", "failure", "planning_completed"],
        ),
        ("context-free", ["run_started", "root_started", "failure"]),
    ],
)
def test_sequence(api: _Sync, way: str, before: list[str]) -> None:
    seen = _observe(api.run, way, api.adapter(acts=_BRANCH), _Observer())
    assert seen.types == [*before, *_LEAF_PHASE, *_END]
    (phase,) = [e for e in seen.events if e.type == "leaf_phase_started"]
    assert (phase.expanded, phase.selected) == (2, 2)


@pytest.mark.parametrize(
    ("act", "failures"), [(_key_error, ["failure"]), (_not_ready, [])]
)
def test_sequence_of_planning_that_raises(
    api: _Sync, act: Any, failures: list[str]
) -> None:
    adapter = api.adapter(acts={"top/b": act})
    seen = _observe(api.run, "contextual", adapter, _Observer())
    assert seen.types == ["run_started", "root_started", *failures, *_END]


def _plan(api: _Sync, observer: _Observer, **kwargs: Any) -> CrawlPlan[Any]:
    context = RunContext(run_id="mine", observer=observer)
    return _wait(
        api.functions[2](_TOP, api.adapter(**kwargs), _CLIENT, context=context)
    )


@pytest.mark.parametrize("status", ["cancelled", "failed"])
def test_sequence_of_a_closed_plan(api: _Sync, status: Any) -> None:
    observer = _Observer()
    plan = _plan(api, observer, acts=_BRANCH)
    planned = observer.types
    assert planned == [
        "run_started",
        "root_started",
        "failure",
        "planning_completed",
    ]
    record = plan.close(status=status)
    _check(observer, record)
    assert observer.types == [*planned, *_END]
    assert observer.events[-2].status == record.status == status
    assert record.accounting_complete is True

    with pytest.raises(PlanAlreadyExecutedError):
        plan.close(status=status)
    assert observer.types == [*planned, *_END]


def test_interrupted_close_has_the_record(api: _Sync) -> None:
    stop = KeyboardInterrupt()
    observer = _Observer(_raise_at("root_finished", stop))
    plan = _plan(api, observer)
    with pytest.raises(KeyboardInterrupt) as caught:
        plan.close(status="cancelled")
    assert caught.value is stop
    _check(observer, cast(Any, stop).run_record)


def test_refused_calls_are_silent(api: _Sync) -> None:
    observer = _Observer()
    plan = _plan(api, observer)
    planned = observer.types
    other = cast(Any, api.adapter(name="other"))
    with pytest.raises(ValueError, match="another plugin"):
        _wait(api.functions[3](plan, other, _CLIENT, RunConfig()))
    with pytest.raises(ValueError, match="status must be"):
        plan.close(status=cast(Any, "done"))
    assert observer.types == planned


def test_planning_without_context_inside_a_run_is_silent(api: _Sync) -> None:
    def plan() -> Any:
        return plan_crawl_sync(_TOP, _Adapter(acts=_BRANCH), _CLIENT).record

    adapter = api.adapter(acts={"top/a/1": plan})
    seen = _observe(api.run, "crawl", adapter, _Observer())
    assert "failure" not in seen.types


def test_plan_made_by_hand(api: _Sync) -> None:
    observer = _Observer()

    def execute(observer: _Observer) -> Any:
        plan = CrawlPlan(
            record="top", leaves=(Ref("x"),), errors=("old", "older")
        )
        adapter = cast(Any, api.adapter())
        context = RunContext(observer=observer)
        return _wait(
            api.functions[3](
                plan,
                adapter,
                _CLIENT,
                RunConfig(),
                adapter.callback,
                context=context,
            )
        )

    seen = _observe(execute, observer)
    assert seen.types[1:4] == ["root_started", "failure", "failure"]
    assert [f.message for f in seen.record.failures] == ["old", "older"]
    assert seen.record.expanded is None


# ---------------------------------------------------------------------------
# Leaves
# ---------------------------------------------------------------------------


@every_way
def test_leaf_finished_has_the_index_seen_by_the_adapter(
    api: _Sync, way: str
) -> None:
    def derive(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
        return plan.excluding(lambda ref: ref.url == "top/a/1")

    adapter = api.adapter(acts={"top/b/1": _not_ready})
    seen = _observe(api.run, way, adapter, _Observer(), derive=derive)
    ended = [e for e in seen.events if e.type == "leaf_finished"]
    assert [e.leaf_index for e in ended] == list(range(len(ended)))
    for event in ended[:-1]:
        for stage in ("consume", "callback"):
            leaf = adapter.leaves.get((stage, event.ref.url))
            if stage == "consume" or event.outcome == "committed":
                assert leaf is not None and leaf.consume_ms is None
                assert leaf == replace(
                    event.ctx, consume_ms=None, callback_ms=None
                )
    assert ended[-1].outcome == "skipped"


def test_leaves_in_flight_keep_index_and_order() -> None:
    """Equal refs end in reverse order, and each fails."""
    seen_by_sink: list[int] = []

    async def main(observer: _Observer) -> Any:
        ended = [asyncio.Event() for _ in range(5)]
        ended[4].set()

        class _Equal(_AsyncAdapter):
            async def consume(self, ref: Ref, client: object) -> Any:
                leaf = current_leaf()
                assert leaf is not None
                await ended[leaf.leaf_index + 1].wait()
                ended[leaf.leaf_index].set()
                seen_by_sink.append(leaf.leaf_index)
                raise KeyError(leaf.leaf_index)

            @property
            def expanders(self) -> Any:
                return (_AsyncLevel(_Same(self, ("x",) * 4)),)

        async with asyncio.timeout(_TIMEOUT):
            return await async_run_crawl(
                _TOP,
                cast(Any, _Equal()),
                _CLIENT,
                RunConfig(async_concurrency=4),
                context=RunContext(observer=observer),
            )

    seen = _observe(lambda o: asyncio.run(main(o)), _Observer())
    ended = [e for e in seen.events if e.type == "leaf_finished"]
    assert [e.leaf_index for e in ended] == seen_by_sink == [3, 2, 1, 0]
    assert [f.message for f in seen.record.failures] == ["3", "2", "1", "0"]


class _Same(_Level):
    def expand(self, ref: Ref, client: object) -> Expansion:
        return Expansion(record="top", child_refs=(Ref("same"),) * 4)


def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the monotonic clock by one that reads the last item."""
    now = [100.0]
    clock = SimpleNamespace(perf_counter=lambda: now[-1])
    monkeypatch.setattr(accounting, "time", clock)
    return now


@pytest.mark.parametrize(
    ("consume", "callback", "expected"),
    [
        (None, None, (2000.0, 500.0)),
        (None, _key_error(), (2000.0, 500.0)),
        (_key_error(), None, (2000.0, None)),
        (LeafRejected("old"), None, (2000.0, None)),
        (Quarantined("x", "check"), None, (2000.0, None)),
    ],
)
def test_durations(
    api: _Sync,
    monkeypatch: pytest.MonkeyPatch,
    consume: Any,
    callback: Any,
    expected: tuple[float, float | None],
) -> None:
    now = _fake_clock(monkeypatch)

    def takes(seconds: float, result: Any) -> Callable[[], Any]:
        def act() -> Any:
            now.append(now[-1] + seconds)
            return result

        return act

    adapter = api.adapter(
        acts={
            "top/a/1": takes(2, consume),
            "callback top/a/1": takes(0.5, callback),
        }
    )
    seen = _observe(api.run, "crawl", adapter, _Observer(), leaf_limit=1)
    (event,) = [e for e in seen.events if e.type == "leaf_finished"]
    assert (event.ctx.consume_ms, event.ctx.callback_ms) == expected


def test_without_callback_there_is_no_callback_duration(api: _Sync) -> None:
    observer = _Observer()
    context = RunContext(observer=observer)
    _wait(
        api.functions[0](
            _TOP, api.adapter(), _CLIENT, RunConfig(), context=context
        )
    )
    ended = [e for e in observer.events if e.type == "leaf_finished"]
    assert [e.ctx.callback_ms for e in ended] == [None] * 4
    assert all(e.ctx.consume_ms is not None for e in ended)


def test_rejection_without_a_reason_attribute(api: _Sync) -> None:
    class Duplicate(LeafRejected):
        def __init__(self) -> None:
            Exception.__init__(self, "seen before")

    adapter = api.adapter(acts={"top/a/1": Duplicate})
    seen = _observe(api.run, "crawl", adapter, _Observer())
    (reason,) = [e.reason for e in seen.events if getattr(e, "reason", None)]
    assert reason == "seen before"


def test_rejection_with_a_reason_that_raises(api: _Sync) -> None:
    class Duplicate(LeafRejected):
        def __init__(self) -> None:
            Exception.__init__(self, "seen before")

        @property
        def reason(self) -> str:  # pyright: ignore
            raise RuntimeError("no reason")

    adapter = api.adapter(acts={"top/a/1": Duplicate})
    seen = _observe(api.run, "crawl", adapter, _Observer())
    (reason,) = [e.reason for e in seen.events if getattr(e, "reason", None)]
    assert reason == "seen before"
    assert (seen.record.rejected, seen.record.committed) == (1, 3)
    assert seen.error is None


class _NoText(Ref):
    def __str__(self) -> str:
        raise ValueError("no text")


@dataclass(frozen=True)
class _NoTextChildren(_Level):
    def expand(self, ref: Ref, client: object) -> Expansion:
        found = super().expand(ref, client)
        children = tuple(_NoText(cast(Ref, c).url) for c in found.child_refs)
        return replace(found, child_refs=children)


def test_branch_ref_without_text_keeps_the_failure(api: _Sync) -> None:
    class Adapter(api.adapter):
        @property
        def expanders(self) -> Any:
            levels: tuple[Any, ...] = (
                _NoTextChildren(self, ("a", "b")),
                _Level(self, ("1", "2")),
            )
            if api.adapter is _AsyncAdapter:
                return tuple(_AsyncLevel(level) for level in levels)
            return levels

    adapter = Adapter(acts={"top/a": lambda: PartialExpansionError("cut")})
    seen = _observe(api.run, "crawl", adapter, _Observer())
    assert type(seen.error) is ValueError
    assert seen.record.branch_failures == 1
    failures = seen.record.failures
    assert [(f.exc_type, f.branch_isolated) for f in failures] == [
        ("PartialExpansionError", True),
        ("ValueError", False),
    ]
    told = [e.failure for e in seen.events if e.type == "failure"]
    assert told == list(failures)


@pytest.mark.parametrize("act", [_key_error, KeyboardInterrupt])
def test_log_lines_about_a_leaf_have_it_as_current(
    api: _Sync, act: Any
) -> None:
    logged: list[int | None] = []

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if "ref[" in record.getMessage():
                leaf = current_leaf()
                logged.append(None if leaf is None else leaf.leaf_index)

    handler = Handler()
    log = logging.getLogger("ladon")
    log.addHandler(handler)
    after: list[LeafContext | None] = []
    try:
        _observe(
            api.run,
            "contextual",
            api.adapter(acts={"top/a/2": act}),
            _Observer(),
            on_progress=lambda done, total: after.append(current_leaf()),
        )
    finally:
        log.removeHandler(handler)
    assert logged == [1]
    assert after and all(leaf is None for leaf in after)


@pytest.mark.parametrize("where", ["top/a/2", "callback top/a/2"])
def test_logging_that_raises_about_a_leaf_has_its_error_as_context(
    api: _Sync, where: str
) -> None:
    def refuse(record: logging.LogRecord) -> bool:
        if "ref[" in record.getMessage():
            raise RuntimeError("logging is broken")
        return True

    error = _key_error()
    loggers = [
        logging.getLogger(f"ladon.{name}")
        for name in ("runner", "async_runner")
    ]
    for logger in loggers:
        logger.addFilter(refuse)
    try:
        adapter = api.adapter(acts={where: error})
        seen = _observe(api.run, "crawl", adapter, _Observer())
    finally:
        for logger in loggers:
            logger.removeFilter(refuse)
    assert type(seen.error) is RuntimeError
    assert seen.error.__context__ is error


def test_logging_that_raises_about_the_observer_changes_nothing(
    api: _Sync,
) -> None:
    def refuse(record: logging.LogRecord) -> bool:
        raise RuntimeError("logging is broken")

    accounting.logger.addFilter(refuse)
    try:
        seen = _observe(
            api.run,
            "crawl",
            api.adapter(),
            _Observer(_raise_value_error),
        )
    finally:
        accounting.logger.removeFilter(refuse)
    assert seen.error is None
    assert seen.record.committed == 4
    assert seen.record.observer_errors == len(seen.events) - 1


def test_interrupted_admission_starts_no_further_leaf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = KeyboardInterrupt()
    left = [stop]
    admit = LeafPhase.admit

    def once(phase: LeafPhase, index: int) -> Any:
        if left:
            raise left.pop()
        return admit(phase, index)

    monkeypatch.setattr(LeafPhase, "admit", once)
    adapter = _AsyncAdapter()
    seen = _observe(_Async().run, "crawl", adapter, _Observer())
    assert adapter.consumed == []
    assert seen.error is stop


@pytest.mark.parametrize("act", [_asset, _not_ready, _key_error])
def test_state_is_set_before_the_event(
    api: _Sync, monkeypatch: pytest.MonkeyPatch, act: Any
) -> None:
    roots: list[RootState] = []
    start_root = RunState.start_root

    def spy(run: RunState, *args: Any, **kwargs: Any) -> RootState:
        roots.append(start_root(run, *args, **kwargs))
        return roots[-1]

    monkeypatch.setattr(RunState, "start_root", spy)
    closed: list[bool] = []
    noted: list[bool] = []

    def look(event: Any) -> None:
        if event.type == "leaf_finished" and event.outcome != "skipped":
            closed.append(roots[0].closed)
        elif event.type == "failure":
            noted.append(roots[0].failures[-1] is event.failure)

    adapter = api.adapter(acts={"top/a/1": act})
    _observe(api.run, "crawl", adapter, _Observer(look))
    assert closed[0] is (act is not _key_error)
    assert noted == ([] if act is _not_ready else [True])


@both_plans
def test_events_come_before_on_progress(api: _Sync, way: str) -> None:
    order: list[str] = []
    _observe(
        api.run,
        way,
        api.adapter(acts={"top/a/2": _key_error}),
        _Observer(lambda event: order.append(event.type)),
        on_progress=lambda done, total: order.append(f"{done}/{total}"),
        heartbeat_every_leaves=2,
    )
    start = order.index("leaf_phase_started") + 1
    assert order[start:-2] == [
        *("leaf_finished", "1/4"),
        *("failure", "leaf_finished", "progress", "2/4"),
        *("leaf_finished", "3/4"),
        *("leaf_finished", "progress", "4/4"),
    ]


# ---------------------------------------------------------------------------
# Interruption
# ---------------------------------------------------------------------------


def _raise_at(
    event_type: str, *errors: BaseException, when: Any = lambda event: True
) -> Callable[[Any], None]:
    """Raise one error after the other at the events of this type."""
    left = list(errors)

    def act(event: Any) -> None:
        if event.type == event_type and left and when(event):
            raise left.pop(0)

    return act


_ALWAYS_SENT = {
    "run_started",
    "root_started",
    "failure",
    "leaf_phase_started",
    "leaf_finished",
    "progress",
    "root_finished",
    "run_finished",
}
# In the runs of the test below.
_SENT = {
    "crawl": _ALWAYS_SENT,
    "plugin": _ALWAYS_SENT | {"discovery_completed", "discovery_failed"},
    "contextual": _ALWAYS_SENT | {"planning_completed"},
    "context-free": _ALWAYS_SENT,
}


@every_way
@pytest.mark.parametrize("error", [KeyboardInterrupt, asyncio.CancelledError])
@pytest.mark.parametrize("event_type", _LETTERS)
def test_observer_interrupts_at_each_event(
    api: _Sync, way: str, event_type: str, error: type[BaseException]
) -> None:
    stop = error()
    raise_it = _raise_at(event_type, stop)
    consumed_then: list[int] = []
    acts = dict(_BRANCH)
    if event_type == "discovery_failed":
        acts["discover"] = _key_error
    if event_type == "failure" and way == "contextual":
        # Then also a failure while a contextual plan is executed.
        del acts["top/a"]
    adapter = api.adapter(acts=acts)

    def act(event: Any) -> None:
        try:
            raise_it(event)
        except BaseException:
            consumed_then.append(len(adapter.consumed))
            raise

    observer = _Observer(act)
    seen = _observe(api.run, way, adapter, observer, heartbeat_every_leaves=1)
    if event_type not in _SENT[way]:
        assert event_type not in seen.types and seen.error is None
        return
    assert consumed_then, "not interrupted"
    if error is KeyboardInterrupt or api.adapter is _Adapter:
        assert seen.error is stop
    else:
        # asyncio.run() replaces the error of a cancelled task.
        assert type(seen.error) is error
    assert len(adapter.consumed) == consumed_then[0]
    at_the_end = event_type == "run_finished"
    assert seen.record.accounting_complete is at_the_end
    if event_type not in ("run_finished", "discovery_failed"):
        assert seen.record.status is RunStatus.CANCELLED


@pytest.mark.parametrize("act", [_asset, _not_ready, None])
def test_first_leaf_closes_admission(api: _Sync, act: Any) -> None:
    """With one slot, a queued leaf would start as soon as it is released."""
    stop = KeyboardInterrupt()
    observer = _Observer(
        _raise_at("leaf_finished", *([stop] if act is None else []))
    )
    adapter = api.adapter(acts={"top/a/1": act})
    seen = _observe(api.run, "crawl", adapter, observer)
    assert adapter.consumed == ["top/a/1"]
    outcomes = [e.outcome for e in seen.events if e.type == "leaf_finished"]
    assert outcomes[1:] == ["skipped"] * 3
    assert outcomes[0] != "skipped"
    if act is None:
        assert seen.error is stop
        assert seen.record.committed == 1


@every_way
@pytest.mark.parametrize(
    "where", ["leaf_finished", "root_finished", "run_finished"]
)
@pytest.mark.parametrize("first", [KeyboardInterrupt(), AssetDownloadError()])
def test_interruption_during_the_end(
    api: _Sync, way: str, where: str, first: BaseException
) -> None:
    second = KeyboardInterrupt("second")
    third = KeyboardInterrupt("third")
    ending = _raise_at(
        where,
        second,
        when=lambda e: getattr(e, "outcome", "skipped") == "skipped",
    )
    again = _raise_at("run_finished", third)

    def act(event: Any) -> None:
        ending(event)
        again(event)

    adapter = api.adapter(acts={"top/a/1": first})
    seen = _observe(api.run, way, adapter, _Observer(act))

    if isinstance(first, KeyboardInterrupt):
        assert seen.error is first
    else:
        assert seen.error is second
        assert second.__context__ is first
        assert seen.record.status is RunStatus.FAILED
    # The leaves that wait after the one that was interrupted are dropped.
    assert seen.record.skipped == (1 if where == "leaf_finished" else 3)
    assert seen.types[-2:] == _END


def test_interrupted_root_finished_starts_no_other_root(api: _Sync) -> None:
    stop = KeyboardInterrupt()
    adapter = api.adapter(roots=_ROOTS)
    observer = _Observer(_raise_at("root_finished", stop))
    seen = _observe(api.run, "plugin", adapter, observer)
    assert seen.error is stop
    (ended,) = [e for e in seen.events if e.type == "root_finished"]
    assert ended.status is RunStatus.DONE
    assert seen.record.status is RunStatus.CANCELLED
    assert seen.record.roots_skipped == 2


@pytest.mark.parametrize("error", [KeyboardInterrupt(), KeyError("late")])
def test_exception_after_the_last_root_belongs_to_the_run(
    error: BaseException,
) -> None:
    observer = _Observer()
    identity = make_identity(RunContext())
    run = RunState(_Adapter(), identity, RunContext(observer=observer))
    roots: list[RootState] = []
    with pytest.raises(type(error)), run:
        roots.append(run.start_root(_TOP))
        run.finish_root()
        raise error
    record = cast(Any, error).run_record
    status = "failed" if isinstance(error, Exception) else "cancelled"
    assert record.status == status
    assert roots[0].status() == observer.events[1].status == "done"
    assert observer.types == ["root_started", "root_finished", "run_finished"]
    assert observer.events[-1].record is record


def test_not_ready_after_the_end_does_not_fail_the_run(api: _Sync) -> None:
    adapter = api.adapter(acts={"top/a/1": _not_ready})
    seen = _observe(api.run, "crawl", adapter, _Observer())
    assert isinstance(seen.error, ExpansionNotReadyError)
    assert seen.events[-2].status is seen.record.status is RunStatus.NOT_READY


@both_plans
def test_interrupt_from_on_progress(api: _Sync, way: str) -> None:
    stop = KeyboardInterrupt()

    def on_progress(done: int, total: int) -> None:
        raise stop

    adapter = api.adapter()
    seen = _observe(api.run, way, adapter, _Observer(), on_progress=on_progress)
    assert seen.error is stop
    assert (seen.record.committed, seen.record.skipped) == (1, 3)
    assert adapter.consumed == ["top/a/1"]


@pytest.mark.parametrize("way", ["crawl", "plugin"])
@pytest.mark.parametrize("concurrency", [1, 2, 9])
@pytest.mark.parametrize("second", [None, KeyboardInterrupt("second")])
async def test_external_cancellation(
    way: str, concurrency: int, second: BaseException | None
) -> None:
    hanging = asyncio.Event()

    async def hang() -> None:
        hanging.set()
        await asyncio.Event().wait()

    adapter = cast(Any, _AsyncAdapter(acts={"top/a/2": hang}))
    observer = _Observer(
        _raise_at("root_finished", *([] if second is None else [second]))
    )
    config = RunConfig(async_concurrency=concurrency)
    context = RunContext(observer=observer)
    caught: list[Any] = []

    async def caller() -> None:
        try:
            if way == "crawl":
                await async_run_crawl(
                    _TOP, adapter, _CLIENT, config, context=context
                )
            else:
                await async_run_plugin(
                    adapter, _CLIENT, config, context=context
                )
        except BaseException as exc:
            caught.append(exc)

    async with asyncio.timeout(_TIMEOUT) as limit:
        task = asyncio.create_task(caller())
        await hanging.wait()
        task.cancel()
        await task
    assert not limit.expired()
    assert type(caught[0]) is asyncio.CancelledError
    record = cast(Any, caught[0]).run_record
    _check(observer, record)
    assert record.status is RunStatus.CANCELLED
    assert record.accounting_complete is False
    # The leaf that hangs has no outcome.
    assert record.committed + record.skipped == 3


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("interval_s", "every_leaves", "sent_after"),
    [
        # Each leaf takes 10 seconds.
        (None, None, []),
        (None, 1, [1, 2, 3, 4]),
        (None, 3, [3]),
        (20.0, None, [2, 4]),
        (25.0, None, [3]),
        (41.0, None, []),
        # Either one resets both.
        (30.0, 2, [2, 4]),
        (20.0, 3, [2, 4]),
        (30.0, 100, [3]),
    ],
)
@every_way
def test_heartbeat(
    api: _Sync,
    way: str,
    monkeypatch: pytest.MonkeyPatch,
    interval_s: float | None,
    every_leaves: int | None,
    sent_after: list[int],
) -> None:
    now = _fake_clock(monkeypatch)

    def slow() -> None:
        now.append(now[-1] + 10)

    adapter = api.adapter(acts=dict.fromkeys(_LEAVES, slow))
    seen = _observe(
        api.run,
        way,
        adapter,
        _Observer(),
        heartbeat_interval_s=interval_s,
        heartbeat_every_leaves=every_leaves,
    )
    counts = [e.counts for e in seen.events if e.type == "progress"]
    assert [c.committed for c in counts] == sent_after


def test_heartbeat_counts_skipped_leaves_and_planning_time(
    api: _Sync, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _fake_clock(monkeypatch)

    def slow() -> None:
        now.append(now[-1] + 31)

    adapter = api.adapter(acts={"top": slow, "top/a/1": _not_ready})
    seen = _observe(
        api.run, "contextual", adapter, _Observer(), heartbeat_every_leaves=2
    )
    counts = [e.counts for e in seen.events if e.type == "progress"]
    # The first because of the time that planning took.
    assert [(c.deferred, c.skipped) for c in counts] == [(1, 0), (1, 2)]
    # The root is still running.
    assert [c.roots_not_ready for c in counts] == [0, 0]
    assert seen.record.roots_not_ready == 1


def test_progress_has_the_observer_errors_before_it(api: _Sync) -> None:
    observer = _Observer(_raise_value_error)
    seen = _observe(
        api.run, "crawl", api.adapter(), observer, heartbeat_every_leaves=2
    )
    progress = [e for e in seen.events if e.type == "progress"]
    assert len(progress) == 2
    for event in progress:
        assert event.counts.observer_errors == event.seq - 1


# ---------------------------------------------------------------------------
# The observer's surroundings
# ---------------------------------------------------------------------------


def test_error_without_a_readable_message(api: _Sync) -> None:
    def act(event: Any) -> None:
        # str() of this raises ValueError: the integer is too long to convert.
        raise KeyError(10**5000)

    seen = _observe(api.run, "crawl", api.adapter(), _Observer(act))
    assert seen.record.status is RunStatus.DONE


def test_nested_run_is_separate(api: _Sync) -> None:
    inner: list[RunSnapshot] = []
    inner_observer = _Observer()

    def nested() -> None:
        for context in (None, RunContext(observer=inner_observer)):
            result = run_crawl(
                _TOP, _Adapter(), _CLIENT, RunConfig(), context=context
            )
            inner.append(result.run_record)

    adapter = api.adapter(acts={"callback top/a/1": nested})
    seen = _observe(api.run, "crawl", adapter, _Observer())
    assert [record.committed for record in inner] == [4, 4]
    assert seen.types.count("leaf_finished") == 4
    _check(inner_observer, inner[1])


@every_way
def test_without_an_observer_no_event_is_built(
    api: _Sync, way: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(**kwargs: Any) -> Any:
        raise AssertionError("event built")

    for cls in _event_classes():
        monkeypatch.setattr(accounting, cls.__name__, refuse)
    adapter = api.adapter(acts=_BRANCH)
    result = api.run(way, adapter, heartbeat_every_leaves=1)
    assert result.run_record.status is RunStatus.PARTIAL


def test_a_failed_execution_releases_the_plugin(
    api: _Sync, caplog: pytest.LogCaptureFixture
) -> None:
    # pytest keeps log records, and with them the traceback.
    caplog.set_level(logging.CRITICAL, logger="ladon")
    observer = _Observer(_raise_value_error)
    plan = _plan(api, observer)
    adapter = cast(Any, api.adapter(acts={"top/a/1": _asset}))
    executing = weakref.ref(adapter)
    with pytest.raises(AssetDownloadError):
        _wait(api.functions[3](plan, adapter, _CLIENT, RunConfig()))

    del adapter
    gc.collect()
    assert executing() is None
    # The plan and all events are still there.
    assert plan.leaves and observer.types[-1] == "run_finished"


def test_a_failed_leaf_is_released_without_the_garbage_collector(
    api: _Sync, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.CRITICAL, logger="ladon")

    class Error(Exception):
        """Unlike a built-in one, it can have a weak reference."""

    errors: list[weakref.ref[Exception]] = []
    alive: list[bool] = []

    def fail() -> None:
        error = Error()
        errors.append(weakref.ref(error))
        try:
            raise error
        finally:
            # Otherwise this frame, which is in the traceback, keeps it.
            del error

    def look() -> None:
        alive.append(errors[0]() is not None)

    adapter = api.adapter(acts={"top/a/1": fail, "top/b/1": look})
    gc.collect()
    gc.disable()
    try:
        api.run("crawl", adapter)
    finally:
        gc.enable()
    assert alive == [False]
