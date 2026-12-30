# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
"""Contract tests for run identity (ADR-017) across all runner functions.

Identities are recorded from inside the adapter, because that is where
``current_run()`` has to be right.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import pickle
import uuid
from collections.abc import Callable, Sequence
from contextlib import nullcontext, suppress
from dataclasses import FrozenInstanceError, asdict, dataclass, field, replace
from typing import Any, cast

import pytest

import ladon
from ladon import (
    CrawlPlan,
    Expansion,
    PartialExpansionError,
    Ref,
    RunConfig,
    RunContext,
    RunIdentity,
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
from ladon.plugins.errors import AssetDownloadError, LeafUnavailableError
from ladon.run import bind_run, make_identity

_CLIENT = cast(Any, None)
_CONFIG = RunConfig()
_TOP = Ref("https://example.test/top/1")
_TOP_2 = Ref("https://example.test/top/2")

Seen = list[tuple[str, RunIdentity | None]]


def _new_seen() -> Seen:
    return []


@dataclass
class _Adapter:
    """Sync plugin that is its own source, expander and sink."""

    roots: Sequence[Ref] = (_TOP,)
    fail: Callable[[Ref], BaseException | None] = lambda ref: None
    seen: Seen = field(default_factory=_new_seen)
    name: str = "identity"

    @property
    def source(self) -> Any:
        return self

    @property
    def expanders(self) -> Any:
        return (self,)

    @property
    def sink(self) -> Any:
        return self

    def note(self, stage: str) -> None:
        self.seen.append((stage, current_run()))

    def discover(self, client: object) -> Sequence[Ref]:
        self.note("discover")
        return self.roots

    def expand(self, ref: Ref, client: object) -> Expansion:
        self.note("expand")
        return Expansion(
            record=ref.url,
            child_refs=(Ref(f"{ref.url}/leaf/1"), Ref(f"{ref.url}/leaf/2")),
        )

    def consume(self, ref: Ref, client: object) -> str:
        self.note("consume")
        error = self.fail(ref)
        if error is not None:
            raise error
        return ref.url

    def callback(self, record: object, other: object) -> None:
        self.note("callback")

    def progress(self, done: int, total: int) -> None:
        self.note("progress")

    @property
    def identities(self) -> list[RunIdentity | None]:
        return [identity for _, identity in self.seen]

    @property
    def stages(self) -> set[str]:
        return {stage for stage, _ in self.seen}


class _AsyncAdapter(_Adapter):
    """The same adapter with awaitable methods."""

    async def discover(self, client: object) -> Sequence[Ref]:  # type: ignore[override]
        return super().discover(client)

    async def expand(self, ref: Ref, client: object) -> Expansion:  # type: ignore[override]
        await asyncio.sleep(0)
        return super().expand(ref, client)

    async def consume(self, ref: Ref, client: object) -> str:  # type: ignore[override]
        await asyncio.sleep(0)
        return super().consume(ref, client)

    async def callback(self, record: object, other: object) -> None:  # type: ignore[override]
        super().callback(record, other)


def _legacy_plan() -> CrawlPlan[Any]:
    return CrawlPlan(
        record="top", leaves=(Ref("leaf/1"), Ref("leaf/2")), errors=()
    )


@dataclass(frozen=True)
class _Entry:
    """One runner function, callable the same way as the other seven."""

    adapter: type[_Adapter]
    stages: frozenset[str]
    start: Callable[[_Adapter, dict[str, Any]], Any]

    def call(self, adapter: _Adapter, **kwargs: Any) -> Any:
        result = self.start(adapter, kwargs)
        if asyncio.iscoroutine(result):
            return asyncio.run(result)
        return result


_CRAWL = frozenset({"expand", "consume", "callback"})
_PLUGIN = _CRAWL | {"discover"}
_PLAN = frozenset({"expand"})
_EXECUTE = frozenset({"consume", "callback", "progress"})

# Existing parameters are passed positionally, so every test here also covers
# that adding ``context`` did not move them.
_ENTRIES: dict[str, _Entry] = {
    "run_crawl": _Entry(
        _Adapter,
        _CRAWL,
        lambda a, kw: run_crawl(_TOP, a, _CLIENT, _CONFIG, a.callback, **kw),
    ),
    "async_run_crawl": _Entry(
        _AsyncAdapter,
        _CRAWL,
        lambda a, kw: async_run_crawl(
            _TOP, cast(Any, a), _CLIENT, _CONFIG, cast(Any, a.callback), **kw
        ),
    ),
    "run_plugin": _Entry(
        _Adapter,
        _PLUGIN,
        lambda a, kw: run_plugin(a, _CLIENT, _CONFIG, a.callback, **kw),
    ),
    "async_run_plugin": _Entry(
        _AsyncAdapter,
        _PLUGIN,
        lambda a, kw: async_run_plugin(
            cast(Any, a), _CLIENT, _CONFIG, cast(Any, a.callback), **kw
        ),
    ),
    "plan_crawl_sync": _Entry(
        _Adapter,
        _PLAN,
        lambda a, kw: plan_crawl_sync(_TOP, a, _CLIENT, **kw),
    ),
    "plan_crawl": _Entry(
        _AsyncAdapter,
        _PLAN,
        lambda a, kw: plan_crawl(_TOP, cast(Any, a), _CLIENT, **kw),
    ),
    "execute_plan_sync": _Entry(
        _Adapter,
        _EXECUTE,
        lambda a, kw: execute_plan_sync(
            kw.pop("plan", None) or _legacy_plan(),
            a,
            _CLIENT,
            _CONFIG,
            a.callback,
            a.progress,
            **kw,
        ),
    ),
    "execute_plan": _Entry(
        _AsyncAdapter,
        _EXECUTE,
        lambda a, kw: execute_plan(
            kw.pop("plan", None) or _legacy_plan(),
            cast(Any, a),
            _CLIENT,
            _CONFIG,
            cast(Any, a.callback),
            a.progress,
            **kw,
        ),
    ),
}
_PLANNERS = {"plan_crawl_sync", "plan_crawl"}
_PLAN_PAIRS = [
    ("plan_crawl_sync", "execute_plan_sync"),
    ("plan_crawl", "execute_plan"),
]

every_entry = pytest.mark.parametrize("name", list(_ENTRIES))
every_run_entry = pytest.mark.parametrize(
    "name", [name for name in _ENTRIES if name not in _PLANNERS]
)
every_plugin_entry = pytest.mark.parametrize(
    "name", ["run_plugin", "async_run_plugin"]
)
every_plan_pair = pytest.mark.parametrize(("planner", "executor"), _PLAN_PAIRS)


def _only(adapter: _Adapter) -> RunIdentity:
    """Return the single identity the adapter saw."""
    first = adapter.identities[0]
    assert first is not None
    assert all(identity == first for identity in adapter.identities)
    return first


# ---------------------------------------------------------------------------
# RunContext, RunIdentity, labels
# ---------------------------------------------------------------------------


def test_names_are_exported() -> None:
    assert {"RunContext", "RunIdentity", "current_run"} <= set(ladon.__all__)


def test_context_defaults() -> None:
    context = RunContext()
    assert context.run_id is None
    assert context.parent_run_id is None
    assert context.attempt == 1
    assert context.labels == {}


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"run_id": ""}, ValueError),
        ({"attempt": 0}, ValueError),
        ({"attempt": -1}, ValueError),
        ({"attempt": True}, TypeError),
        ({"attempt": "1"}, TypeError),
        ({"attempt": 1.0}, TypeError),
    ],
)
def test_context_rejects_invalid_values(
    kwargs: dict[str, Any], error: type[Exception]
) -> None:
    with pytest.raises(error):
        RunContext(**kwargs)


def test_labels_are_a_read_only_copy() -> None:
    original = {"env": "prod"}
    context = RunContext(labels=original)
    original["env"] = "changed"

    assert context.labels == {"env": "prod"}
    with pytest.raises(TypeError):
        cast(Any, context.labels)["env"] = "changed"
    with pytest.raises(FrozenInstanceError):
        cast(Any, context).labels = {}


@pytest.mark.parametrize(
    "value",
    [
        RunContext(run_id="r", labels={"env": "prod"}),
        make_identity(RunContext(run_id="r", labels={"env": "prod"})),
    ],
)
def test_labels_survive_copying(value: RunContext | RunIdentity) -> None:
    pickled = pickle.loads(pickle.dumps(value))
    copied = copy.deepcopy(value)
    as_dict = asdict(value)
    assert pickled == value
    assert copied == value
    assert as_dict["labels"] == {"env": "prod"}
    for labels in (pickled.labels, copied.labels, as_dict["labels"]):
        with pytest.raises(TypeError):
            cast(Any, labels)["env"] = "changed"
    assert "{'env': 'prod'}" in repr(value)


def _unchanged(context: RunContext) -> RunContext:
    return context


@pytest.mark.parametrize("wrap", [_unchanged, make_identity])
def test_labels_count_for_equality_but_not_for_hash(
    wrap: Callable[[RunContext], object],
) -> None:
    one = wrap(RunContext(run_id="r", labels={"env": "prod"}))
    other = wrap(RunContext(run_id="r", labels={"env": "test"}))
    assert one != other
    assert hash(one) == hash(other)


# ---------------------------------------------------------------------------
# Every entry point
# ---------------------------------------------------------------------------


@every_entry
def test_supplied_identity_is_visible_in_every_stage(name: str) -> None:
    entry = _ENTRIES[name]
    adapter = entry.adapter()

    entry.call(
        adapter,
        context=RunContext(
            run_id="mine", parent_run_id="parent", attempt=3, labels={"a": "b"}
        ),
    )

    assert adapter.stages == entry.stages
    assert _only(adapter) == RunIdentity(
        run_id="mine",
        parent_run_id="parent",
        attempt=3,
        labels={"a": "b"},
        run_id_generated=False,
    )
    assert current_run() is None


@every_entry
def test_missing_run_id_is_generated(name: str) -> None:
    entry = _ENTRIES[name]
    adapter = entry.adapter()

    entry.call(adapter, context=RunContext(attempt=2))

    identity = _only(adapter)
    assert uuid.UUID(identity.run_id).version == 4
    assert identity.run_id_generated
    assert identity.attempt == 2


@every_run_entry
def test_each_call_without_context_is_a_fresh_run(name: str) -> None:
    entry = _ENTRIES[name]
    first, second = entry.adapter(), entry.adapter()
    outer = make_identity(RunContext(run_id="outer"))

    with bind_run(outer):
        entry.call(first)
        assert current_run() is outer
    entry.call(second)

    run_ids = {_only(first).run_id, _only(second).run_id}
    assert len(run_ids | {"outer"}) == 3
    assert _only(first).run_id_generated


@pytest.mark.parametrize("name", sorted(_PLANNERS))
def test_planning_without_context_leaves_the_binding_alone(name: str) -> None:
    entry = _ENTRIES[name]
    adapter = entry.adapter()
    outer = make_identity(RunContext(run_id="outer"))

    plan = entry.call(adapter)
    with bind_run(outer):
        entry.call(adapter)

    assert plan.context is None
    assert adapter.identities == [None, outer]


@every_plugin_entry
def test_all_roots_of_a_plugin_share_one_run(name: str) -> None:
    entry = _ENTRIES[name]
    adapter = entry.adapter(roots=(_TOP, _TOP_2))

    result = entry.call(adapter)

    assert len(result.results) == 2
    assert _only(adapter).run_id_generated


# ---------------------------------------------------------------------------
# Binding is undone on every exit path
# ---------------------------------------------------------------------------


class _Abort(BaseException):
    pass


# Without an event loop in between, so that the coroutine and the assertions
# share one context: asyncio.run() would hide a missing reset.
def _drive(result: Any) -> None:
    if asyncio.iscoroutine(result):
        # StopIteration is how a coroutine driven by hand returns.
        with suppress(StopIteration):
            result.send(None)


@pytest.mark.parametrize("error", [RuntimeError("boom"), _Abort("boom")])
@pytest.mark.parametrize("outer", [None, "outer"])
@pytest.mark.parametrize("name", ["run_plugin", "async_run_plugin"])
def test_binding_is_restored_after_discovery_raises(
    name: str, outer: str | None, error: BaseException
) -> None:
    class _Failing(_Adapter):
        def discover(self, client: object) -> Sequence[Ref]:
            self.note("discover")
            raise error

    class _AsyncFailing(_Adapter):
        async def discover(self, client: object) -> Sequence[Ref]:  # type: ignore[override]
            self.note("discover")
            raise error

    adapter = _AsyncFailing() if name.startswith("async") else _Failing()
    before = None if outer is None else make_identity(RunContext(run_id=outer))

    def check() -> None:
        # An Exception is returned as a discovery failure, not raised.
        raises = (
            nullcontext()
            if isinstance(error, Exception)
            else pytest.raises(type(error))
        )
        with raises:
            _drive(_ENTRIES[name].start(adapter, {}))
        assert current_run() is before

    if before is None:
        check()
    else:
        with bind_run(before):
            check()
    assert _only(adapter).run_id != outer


@pytest.mark.parametrize(
    "error", [None, AssetDownloadError("boom"), _Abort("boom")]
)
@pytest.mark.parametrize(
    "name", ["run_crawl", "run_plugin", "execute_plan_sync"]
)
def test_sync_binding_is_restored(
    name: str, error: BaseException | None
) -> None:
    adapter = _Adapter(fail=lambda ref: error)
    outer = make_identity(RunContext(run_id="outer"))

    with bind_run(outer):
        if error is None:
            _ENTRIES[name].call(adapter)
        else:
            with pytest.raises(type(error)):
                _ENTRIES[name].call(adapter)
        assert current_run() is outer
    assert current_run() is None


@pytest.mark.parametrize("error", [AssetDownloadError("boom"), _Abort("boom")])
@pytest.mark.parametrize(
    "name", ["async_run_crawl", "async_run_plugin", "execute_plan"]
)
async def test_async_binding_is_restored_after_failure(
    name: str, error: BaseException
) -> None:
    adapter = _AsyncAdapter(fail=lambda ref: error)
    outer = make_identity(RunContext(run_id="outer"))

    with bind_run(outer):
        with pytest.raises(type(error)):
            await _ENTRIES[name].start(adapter, {})
        assert current_run() is outer
    assert current_run() is None


@pytest.mark.parametrize("outer", [None, "outer"])
@pytest.mark.parametrize(
    "name",
    ["async_run_crawl", "async_run_plugin", "plan_crawl", "execute_plan"],
)
async def test_async_binding_is_restored_after_success(
    name: str, outer: str | None
) -> None:
    before = None if outer is None else make_identity(RunContext(run_id=outer))

    async def check() -> None:
        # Planning only binds when it is given a context.
        await _ENTRIES[name].start(_AsyncAdapter(), {"context": RunContext()})
        assert current_run() is before

    if before is None:
        await check()
    else:
        with bind_run(before):
            await check()


@dataclass(frozen=True)
class _FrozenError(AssetDownloadError):
    reason: str


@every_entry
async def test_frozen_dataclass_error_is_not_replaced(name: str) -> None:
    entry = _ENTRIES[name]
    error = _FrozenError("boom")

    def refuse(ref: Ref, client: object) -> Expansion:
        raise error

    adapter = entry.adapter(fail=lambda ref: error)
    if name in _PLANNERS:
        cast(Any, adapter).expand = refuse
    outer = make_identity(RunContext(run_id="outer"))

    with bind_run(outer):
        with pytest.raises(_FrozenError) as caught:
            result = entry.start(adapter, {"context": RunContext()})
            if asyncio.iscoroutine(result):
                await result
        assert current_run() is outer

    assert caught.value is error


@pytest.mark.parametrize("name", sorted(_PLANNERS))
def test_binding_is_restored_after_planning_fails(name: str) -> None:
    class _Failing(_Adapter):
        def expand(self, ref: Ref, client: object) -> Expansion:
            raise PartialExpansionError("boom")

    with pytest.raises(PartialExpansionError):
        _drive(_ENTRIES[name].start(_Failing(), {"context": RunContext()}))
    assert current_run() is None


async def test_concurrent_runs_do_not_see_each_other() -> None:
    adapters = {run_id: _AsyncAdapter() for run_id in ("one", "two")}

    await asyncio.gather(
        *(
            _ENTRIES["async_run_plugin"].start(
                adapter, {"context": RunContext(run_id=run_id)}
            )
            for run_id, adapter in adapters.items()
        )
    )

    for run_id, adapter in adapters.items():
        assert _only(adapter).run_id == run_id


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def _same(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
    return plan


def _filtered(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
    return plan.excluding(lambda ref: ref.url.endswith("/2"))


def _limited(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
    return plan.limited_to(1)


@pytest.mark.parametrize("derive", [_same, _filtered, _limited])
@every_plan_pair
def test_plan_executes_under_its_planning_identity(
    planner: str,
    executor: str,
    derive: Callable[[CrawlPlan[Any]], CrawlPlan[Any]],
) -> None:
    planning = _ENTRIES[planner].adapter()
    execution = _ENTRIES[executor].adapter()

    plan = _ENTRIES[planner].call(
        planning, context=RunContext(labels={"env": "prod"})
    )
    _ENTRIES[executor].call(execution, plan=derive(plan))

    assert _only(execution) == _only(planning)
    assert _only(execution).run_id_generated


@every_plan_pair
def test_plan_accepts_the_identical_context(
    planner: str, executor: str
) -> None:
    context = RunContext(run_id="mine")
    plan = _ENTRIES[planner].call(_ENTRIES[planner].adapter(), context=context)
    adapter = _ENTRIES[executor].adapter()

    _ENTRIES[executor].call(adapter, plan=plan, context=context)

    assert _only(adapter).run_id == "mine"


@pytest.mark.parametrize(
    "case", ["other context", "hand-built", "replaced", "removed"]
)
@every_plan_pair
def test_conflicting_plan_context_is_refused(
    planner: str, executor: str, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    context = RunContext(run_id="mine")
    # Equal is not enough: it must be the same object.
    equal = RunContext(run_id="mine")
    plan = _ENTRIES[planner].call(_ENTRIES[planner].adapter(), context=context)
    kwargs: dict[str, Any] = {
        "other context": {"plan": plan, "context": equal},
        "hand-built": {"plan": replace(_legacy_plan(), context=context)},
        "replaced": {"plan": replace(plan, context=equal)},
        "removed": {"plan": replace(plan, context=None)},
    }[case]
    adapter = _ENTRIES[executor].adapter()

    caplog.clear()
    with (
        caplog.at_level(logging.DEBUG, logger="ladon"),
        pytest.raises(ValueError, match="context"),
    ):
        _ENTRIES[executor].call(adapter, **kwargs)

    assert adapter.seen == []
    assert [r for r in caplog.records if r.name.startswith("ladon")] == []


@every_plan_pair
def test_context_free_plan_is_reusable(planner: str, executor: str) -> None:
    plan = _ENTRIES[planner].call(_ENTRIES[planner].adapter())
    supplied, generated = (_ENTRIES[executor].adapter() for _ in range(2))

    _ENTRIES[executor].call(
        supplied, plan=plan, context=RunContext(run_id="mine")
    )
    _ENTRIES[executor].call(generated, plan=plan)

    assert _only(supplied).run_id == "mine"
    assert _only(generated).run_id_generated


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------


def _leaf_errors(ref: Ref) -> Exception:
    return (
        LeafUnavailableError("gone")
        if ref.url.endswith("/1")
        else RuntimeError("broken")
    )


def _runner_run_ids(caplog: pytest.LogCaptureFixture) -> list[object]:
    return [
        record.__dict__["run_id"]
        for record in caplog.records
        if record.name in ("ladon.runner", "ladon.async_runner")
    ]


@every_entry
def test_every_runner_record_has_the_run_id(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    entry = _ENTRIES[name]
    with caplog.at_level(logging.DEBUG, logger="ladon"):
        entry.call(
            entry.adapter(fail=_leaf_errors), context=RunContext(run_id="mine")
        )

    # Started and finished, plus one record per failed leaf.
    expected = 2 if name in _PLANNERS else 4
    assert _runner_run_ids(caplog) == ["mine"] * expected


@every_run_entry
def test_fatal_leaf_record_has_the_run_id(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    entry = _ENTRIES[name]
    adapter = entry.adapter(fail=lambda ref: AssetDownloadError("fatal"))
    with (
        caplog.at_level(logging.DEBUG, logger="ladon"),
        pytest.raises(AssetDownloadError),
    ):
        entry.call(adapter, context=RunContext(run_id="mine"))

    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert set(_runner_run_ids(caplog)) == {"mine"}


def test_log_filter_outside_a_run_and_with_an_existing_run_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("ladon.runner")
    with caplog.at_level(logging.INFO, logger="ladon.runner"):
        logger.info("outside")
        logger.info("outside, preset", extra={"run_id": "kept"})
        with bind_run(make_identity(RunContext(run_id="mine"))):
            logger.info("inside, preset", extra={"run_id": "replaced"})

    assert _runner_run_ids(caplog) == [None, "kept", "mine"]


def test_log_filter_replaces_a_run_id_preset_by_the_record_factory(
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = original(*args, **kwargs)
        record.__dict__["run_id"] = None
        return record

    adapter = _Adapter()
    logging.setLogRecordFactory(factory)
    try:
        with caplog.at_level(logging.DEBUG, logger="ladon"):
            run_crawl(
                _TOP,
                adapter,
                _CLIENT,
                _CONFIG,
                context=RunContext(run_id="mine"),
            )
    finally:
        logging.setLogRecordFactory(original)

    run_ids = _runner_run_ids(caplog)
    assert run_ids
    assert set(run_ids) == {"mine"}


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


@dataclass
class _HangingAdapter(_AsyncAdapter):
    """Suspends in discovery and in the sink until cancelled."""

    entered: asyncio.Event = field(default_factory=asyncio.Event)

    async def _hang(self) -> None:
        self.entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.note("finally")

    async def discover(self, client: object) -> Sequence[Ref]:  # type: ignore[override]
        await self._hang()
        return ()

    async def consume(self, ref: Ref, client: object) -> str:  # type: ignore[override]
        await self._hang()
        return ref.url


@pytest.mark.parametrize("name", ["async_run_plugin", "execute_plan"])
def test_cancellation_restores_the_outer_identity(name: str) -> None:
    adapter = _HangingAdapter()
    outer = make_identity(RunContext(run_id="outer"))
    context = RunContext(run_id="crawl")
    after: list[RunIdentity | None] = []

    async def caller() -> None:
        with bind_run(outer):
            try:
                await _ENTRIES[name].start(adapter, {"context": context})
            except asyncio.CancelledError:
                after.append(current_run())

    async def scenario() -> None:
        task = asyncio.create_task(caller())
        await adapter.entered.wait()
        task.cancel()
        await task

    asyncio.run(scenario())

    assert "finally" in adapter.stages
    assert _only(adapter).run_id == "crawl"
    assert after == [outer]


# ---------------------------------------------------------------------------
# Plan subclasses
# ---------------------------------------------------------------------------


def test_plan_subclass_can_add_a_required_field() -> None:
    @dataclass(frozen=True)
    class TaggedPlan(CrawlPlan[Any]):
        tag: str

    plan = TaggedPlan("top", (), (), "a")

    assert plan.tag == "a"
    assert plan.context is None


def test_plan_subclass_with_its_own_constructor_can_be_filtered() -> None:
    class CustomPlan(CrawlPlan[Any]):
        def __init__(
            self,
            record: object,
            leaves: tuple[Any, ...],
            errors: tuple[str, ...],
        ) -> None:
            super().__init__(record=record, leaves=leaves, errors=errors)

    plan = CustomPlan("top", (1, 2, 3), ("broken",))

    for derived, leaves in (
        (plan.excluding(lambda leaf: leaf == 1), (2, 3)),
        (plan.limited_to(1), (1,)),
    ):
        assert type(derived) is CrawlPlan
        assert derived == CrawlPlan("top", leaves, ("broken",))


def test_exit_code_for_every_status() -> None:
    from ladon import RunStatus, exit_code_for
    from ladon.run import exit_code_for as module_exit_code_for

    expected = {
        RunStatus.DONE: 0,
        RunStatus.FAILED: 1,
        RunStatus.PARTIAL: 2,
        RunStatus.DISCOVERY_FAILED: 3,
        RunStatus.DISCOVERY_EMPTY: 3,
        RunStatus.CANCELLED: 4,
        RunStatus.NOT_READY: 75,
    }
    assert set(expected) == set(RunStatus)
    assert exit_code_for is module_exit_code_for
    for status, code in expected.items():
        assert exit_code_for(status) == code
