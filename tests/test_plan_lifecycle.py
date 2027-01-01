# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
# pyright: reportUnknownLambdaType=false
"""Contract tests: a plan made with a context is one run (ADR-017, part 13).

Most tests run for every combination of a sync or async planner and executor.
"""

from __future__ import annotations

import asyncio
import copy
import gc
import inspect
import logging
import os
import pickle
import select
import signal
import threading
import weakref
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields, replace
from itertools import combinations
from typing import Any, cast

import pytest

from ladon import (
    AssetDownloadError,
    CrawlPlan,
    Expansion,
    ExpansionNotReadyError,
    PartialExpansionError,
    PlanAlreadyExecutedError,
    Ref,
    RootStatus,
    RunConfig,
    RunContext,
    RunResult,
    RunSnapshot,
    RunStatus,
    current_run,
    execute_plan,
    execute_plan_sync,
    plan_crawl,
    plan_crawl_sync,
)
from ladon._accounting import RunState
from ladon.run import make_identity

_CLIENT = cast(Any, None)
_TOP = Ref("top")
_TIMEOUT = 10


def _no_calls() -> list[str]:
    return []


def _nothing() -> None:
    return None


@dataclass
class _Adapter:
    """top -> a, bad, b -> a/1, a/2, b/1, b/2. The branch ``bad`` fails."""

    name: str = "lifecycle"
    # Raised if it is an exception, called if it is a function.
    version_is: Any = None
    in_consume: Callable[[], Any] = _nothing
    consumed: list[str] = field(default_factory=_no_calls)

    @property
    def version(self) -> Any:
        if isinstance(self.version_is, Exception):
            raise self.version_is
        return "1" if self.version_is is None else self.version_is()

    @property
    def source(self) -> Any:
        return self

    @property
    def expanders(self) -> Any:
        return (_Level(("a", "bad", "b")), _Level(("1", "2")))

    @property
    def sink(self) -> Any:
        return self

    def consume(self, ref: Ref, client: object) -> Any:
        self.consumed.append(ref.url)
        self.in_consume()
        return ref.url


class _AsyncAdapter(_Adapter):
    @property
    def expanders(self) -> Any:
        return tuple(_AsyncLevel(level) for level in super().expanders)

    async def consume(self, ref: Ref, client: object) -> Any:
        self.consumed.append(ref.url)
        waiting = self.in_consume()
        if inspect.isawaitable(waiting):
            await waiting
        return ref.url


@dataclass(frozen=True)
class _Level:
    names: tuple[str, ...]

    def expand(self, ref: Ref, client: object) -> Expansion:
        if ref.url == "top/bad":
            raise PartialExpansionError("page 2 missing")
        return Expansion(
            record=f"record of {ref.url}",
            child_refs=tuple(Ref(f"{ref.url}/{name}") for name in self.names),
        )


@dataclass(frozen=True)
class _AsyncLevel:
    level: _Level

    async def expand(self, ref: Ref, client: object) -> Expansion:
        return self.level.expand(ref, client)


def _wait(call: Any) -> Any:
    return asyncio.run(call) if inspect.iscoroutine(call) else call


@dataclass(frozen=True)
class _Api:
    planner: Any
    executor: Any

    def planning_adapter(self, **kwargs: Any) -> Any:
        sync = self.planner is plan_crawl_sync
        return (_Adapter if sync else _AsyncAdapter)(**kwargs)

    def adapter(self, **kwargs: Any) -> Any:
        sync = self.executor is execute_plan_sync
        return (_Adapter if sync else _AsyncAdapter)(**kwargs)

    def plan(
        self, context: RunContext | None = None, adapter: Any = None
    ) -> CrawlPlan[Any]:
        adapter = adapter or self.planning_adapter()
        return _wait(self.planner(_TOP, adapter, _CLIENT, context=context))

    def execute(
        self,
        plan: CrawlPlan[Any],
        adapter: Any = None,
        limit: int = 0,
        **kwargs: Any,
    ) -> RunResult:
        config = RunConfig(leaf_limit=limit, async_concurrency=1)
        adapter = adapter or self.adapter()
        return _wait(self.executor(plan, adapter, _CLIENT, config, **kwargs))


@pytest.fixture(
    params=[
        _Api(plan_crawl_sync, execute_plan_sync),
        _Api(plan_crawl, execute_plan),
        _Api(plan_crawl_sync, execute_plan),
        _Api(plan_crawl, execute_plan_sync),
    ],
    ids=["sync", "async", "sync-async", "async-sync"],
)
def api(request: pytest.FixtureRequest) -> _Api:
    return request.param


_PER_RUN = {"run_id", "run_id_generated", "started_at", "finished_at"}


def _facts(record: RunSnapshot) -> dict[str, Any]:
    """Everything in a record that two equal runs have in common."""
    return {
        f.name: getattr(record, f.name)
        for f in fields(record)
        if f.name not in _PER_RUN
    }


def _assert_same_run(result: RunResult, expected: RunResult) -> None:
    assert result == expected
    assert result.errors == expected.errors
    assert _facts(result.run_record) == _facts(expected.run_record)


pytestmark = pytest.mark.filterwarnings(
    "ignore:the 'errors' field is deprecated:DeprecationWarning"
)


# ---------------------------------------------------------------------------
# One run: planning and execution
# ---------------------------------------------------------------------------


def _same(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
    return plan


def _filtered(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
    return plan.excluding(lambda ref: ref.url == "top/a/1")


def _limited(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
    return plan.limited_to(3)


_FAMILY = [_same, _filtered, _limited, replace, copy.copy]
every_member = pytest.mark.parametrize("derive", _FAMILY)


@every_member
@pytest.mark.parametrize("limit", [0, 2])
def test_execution_equals_that_of_a_plan_without_context(
    api: _Api, derive: Callable[[CrawlPlan[Any]], CrawlPlan[Any]], limit: int
) -> None:
    expected = api.execute(derive(api.plan()), limit=limit)
    plan = api.plan(RunContext(run_id="mine"))
    result = api.execute(derive(plan), limit=limit)

    _assert_same_run(result, expected)
    record = result.run_record
    assert record.run_id == "mine"
    assert (record.branch_failures, record.expanded) == (1, 4)
    assert record.status is RunStatus.PARTIAL
    # Compared apart, because == ignores it.
    assert [f.ts for f in record.failures] == [f.ts for f in plan.failures]
    assert record.started_at <= plan.failures[0].ts


def test_only_the_leaves_come_from_the_executed_plan(api: _Api) -> None:
    expected = api.execute(api.plan().limited_to(2))
    plan = api.plan(RunContext())
    changed = replace(
        plan,
        leaves=plan.leaves[:2],
        record="other",
        errors=("other",),
        failures=(),
        top_ref="other",
        expanded=99,
    )
    _assert_same_run(api.execute(changed), expected)


@pytest.mark.parametrize("context", [None, RunContext()])
@pytest.mark.parametrize(
    "limit, expanded, selected",
    [(0, None, 5), (4, 4, 4), (2, 4, 2)],
)
def test_more_selected_than_found_makes_expanded_unknown(
    api: _Api,
    context: RunContext | None,
    limit: int,
    expanded: int | None,
    selected: int,
) -> None:
    plan = api.plan(context)
    changed = replace(plan, leaves=(*plan.leaves, Ref("extra")))
    record = api.execute(changed, limit=limit).run_record
    assert (record.expanded, record.selected) == (expanded, selected)


# ---------------------------------------------------------------------------
# One claim
# ---------------------------------------------------------------------------


def _close(api: _Api, plan: CrawlPlan[Any]) -> object:
    return plan.close(status="cancelled")


def _execute(api: _Api, plan: CrawlPlan[Any]) -> object:
    return api.execute(plan)


@every_member
@pytest.mark.parametrize("derived_first", [True, False])
@pytest.mark.parametrize("first", [_execute, _close])
@pytest.mark.parametrize("second", [_execute, _close])
def test_a_plan_and_those_derived_from_it_run_once(
    api: _Api,
    derive: Callable[[CrawlPlan[Any]], CrawlPlan[Any]],
    derived_first: bool,
    first: Callable[[_Api, CrawlPlan[Any]], object],
    second: Callable[[_Api, CrawlPlan[Any]], object],
) -> None:
    plan = api.plan(RunContext(run_id="mine"))
    plans = [derive(plan), plan] if derived_first else [plan, derive(plan)]
    first(api, plans[0])
    with pytest.raises(PlanAlreadyExecutedError, match="'mine'") as caught:
        second(api, plans[1])
    assert isinstance(caught.value, ValueError)
    assert not hasattr(caught.value, "run_record")


@pytest.mark.parametrize(
    "error",
    [
        AssetDownloadError("disk full"),
        ExpansionNotReadyError("later"),
        KeyboardInterrupt(),
    ],
    ids=lambda error: type(error).__name__,
)
def test_an_execution_that_raises_keeps_the_claim(
    api: _Api, error: BaseException
) -> None:
    def fail() -> None:
        raise error

    plan = api.plan(RunContext())
    with pytest.raises(type(error)):
        api.execute(plan, api.adapter(in_consume=fail))

    adapter = api.adapter()
    with pytest.raises(PlanAlreadyExecutedError):
        api.execute(plan, adapter)
    with pytest.raises(PlanAlreadyExecutedError):
        plan.close(status="failed")
    assert adapter.consumed == []


def test_a_finished_plan_does_not_keep_the_plugin(
    api: _Api, caplog: pytest.LogCaptureFixture
) -> None:
    # pytest keeps log records, and with them the traceback.
    caplog.set_level(logging.CRITICAL, logger="ladon")

    def fail() -> None:
        raise AssetDownloadError("disk full")

    plan = api.plan(RunContext())
    variant = plan.limited_to(1)
    adapter = api.adapter(in_consume=fail)
    executing = weakref.ref(adapter)
    with pytest.raises(AssetDownloadError):
        api.execute(plan, adapter)

    del adapter
    gc.collect()
    assert executing() is None
    for kept in (plan, variant):
        with pytest.raises(PlanAlreadyExecutedError):
            kept.close(status="failed")


def _in_fork(call: Callable[[], object]) -> str:
    """Return how the call ends in a forked process."""
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        try:
            try:
                end = f"returned {type(call()).__name__}"
            except Exception as exc:
                end = f"{type(exc).__name__}: {exc}"
            os.write(writer, end.encode())
        finally:
            os._exit(0)
    os.close(writer)
    try:
        ready, _, _ = select.select([reader], [], [], _TIMEOUT)
        return os.read(reader, 4096).decode() if ready else "timed out"
    finally:
        os.close(reader)
        os.kill(child, signal.SIGKILL)
        os.waitpid(child, 0)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
# Python 3.12+ warns if an earlier test left a thread behind.
@pytest.mark.filterwarnings("ignore:.*fork:DeprecationWarning")
@pytest.mark.parametrize("end", [_execute, _close])
def test_a_forked_process_cannot_end_the_run(
    api: _Api, end: Callable[[_Api, CrawlPlan[Any]], object]
) -> None:
    plan = api.plan(RunContext())
    refused = _in_fork(lambda: end(api, plan))
    assert refused.startswith("ValueError: ")
    assert "plan without a context and pass context=" in refused
    assert api.execute(plan).committed == 4
    # The process is checked before the claim.
    assert _in_fork(lambda: end(api, plan)) == refused


class _SlowlyChecked(list[RunState]):
    """Lets no thread go on from a check before both threads have checked."""

    def __init__(
        self, claim: list[RunState], barrier: threading.Barrier
    ) -> None:
        super().__init__(claim)
        self.barrier = barrier

    def __len__(self) -> int:
        length = super().__len__()
        self.barrier.wait(_TIMEOUT)
        return length


def _race(calls: list[Callable[[], Any]]) -> list[Any]:
    """Run the calls in one thread each; return their results or errors."""
    with ThreadPoolExecutor(len(calls)) as pool:
        futures = [pool.submit(call) for call in calls]
        return [future.exception() or future.result() for future in futures]


@pytest.mark.parametrize("at", ["plugin check", "claim"])
def test_one_of_two_threads_gets_the_plan(api: _Api, at: str) -> None:
    plan = api.plan(RunContext())
    barrier = threading.Barrier(2)

    def version() -> int:
        # Read after the check for a claim and before the claim itself.
        barrier.wait(_TIMEOUT)
        return 1

    adapters = [api.adapter() for _ in range(2)]
    if at == "plugin check":
        adapters = [api.adapter(version_is=version) for _ in range(2)]
    else:
        # Makes a claim that checks and then sets fail every time.
        lifecycle = cast(Any, plan)._lifecycle
        lifecycle._claim = _SlowlyChecked(lifecycle._claim, barrier)

    ends = _race([lambda a=a: api.execute(plan, a) for a in adapters])

    assert sorted(type(end).__name__ for end in ends) == [
        "PlanAlreadyExecutedError",
        "RunResult",
    ]
    assert sorted(len(adapter.consumed) for adapter in adapters) == [0, 4]


def test_one_of_two_tasks_gets_the_plan() -> None:
    async def main() -> None:
        plan = await plan_crawl(
            _TOP, cast(Any, _AsyncAdapter()), _CLIENT, context=RunContext()
        )
        started, release = asyncio.Event(), asyncio.Event()

        def wait() -> Any:
            started.set()
            return release.wait()

        first = asyncio.create_task(
            execute_plan(
                plan,
                cast(Any, _AsyncAdapter(in_consume=wait)),
                _CLIENT,
                RunConfig(),
            )
        )
        # Ends the wait below if the execution fails before consume().
        first.add_done_callback(lambda _: started.set())
        second = _AsyncAdapter()
        try:
            await asyncio.wait_for(started.wait(), _TIMEOUT)
            with pytest.raises(PlanAlreadyExecutedError):
                await execute_plan(
                    plan, cast(Any, second), _CLIENT, RunConfig()
                )
        finally:
            release.set()
            result = await asyncio.wait_for(first, _TIMEOUT)
        assert result.committed == 4
        assert second.consumed == []

    asyncio.run(main())


def test_two_tasks_started_together_run_the_plan_once() -> None:
    async def main() -> list[Any]:
        adapter = cast(Any, _AsyncAdapter())
        plan = await plan_crawl(_TOP, adapter, _CLIENT, context=RunContext())
        return await asyncio.gather(
            *(
                execute_plan(plan, adapter, _CLIENT, RunConfig())
                for _ in range(2)
            ),
            return_exceptions=True,
        )

    ends = asyncio.run(main())
    assert [type(end) for end in ends] == [RunResult, PlanAlreadyExecutedError]


# ---------------------------------------------------------------------------
# Checks before the claim
# ---------------------------------------------------------------------------


async def _async_progress(done: int, total: int) -> None:
    pass


def _bad_metadata(api: _Api, plan: CrawlPlan[Any], call: Any) -> Any:
    return replace(plan, context=replace(cast(Any, plan.context)))


def _claimed(api: _Api, plan: CrawlPlan[Any], call: Any) -> Any:
    # The original: an earlier defect may have changed the plan's context.
    call["original"].close(status="cancelled")
    return plan


def _other_context(api: _Api, plan: CrawlPlan[Any], call: Any) -> Any:
    call["context"] = RunContext(run_id="mine")
    return plan


def _bad_failures(api: _Api, plan: CrawlPlan[Any], call: Any) -> Any:
    bad = replace(plan.failures[0], stage="consume")
    return replace(plan, failures=(bad,))


def _other_plugin(api: _Api, plan: CrawlPlan[Any], call: Any) -> Any:
    call["adapter"] = api.adapter(name="other")
    return plan


def _bad_progress(api: _Api, plan: CrawlPlan[Any], call: Any) -> Any:
    call["on_progress"] = _async_progress
    return plan


# In the order in which they are checked.
_DEFECTS: list[tuple[Any, type[Exception], str]] = [
    (_bad_metadata, ValueError, "CrawlPlan.context is not"),
    (_claimed, PlanAlreadyExecutedError, "already executed"),
    (_other_context, ValueError, "context= differs"),
    (_bad_failures, ValueError, "CrawlPlan.failures"),
    (_other_plugin, ValueError, "another plugin"),
    (_bad_progress, TypeError, "on_progress"),
]


@pytest.mark.parametrize(
    "defects",
    [(defect,) for defect in _DEFECTS] + list(combinations(_DEFECTS, 2)),
    ids=lambda defects: "+".join(d[0].__name__ for d in defects),
)
def test_checks_run_in_order_and_change_nothing(
    api: _Api, defects: tuple[tuple[Any, type[Exception], str], ...]
) -> None:
    applied = [defect for defect, _, _ in defects]
    if _bad_progress in applied and api.executor is execute_plan_sync:
        pytest.skip("only the async runner checks on_progress")
    original = api.plan(RunContext(run_id="mine"))
    call: dict[str, Any] = {"original": original, "adapter": api.adapter()}
    plan = original
    for defect in applied:
        plan = defect(api, plan, call)
    del call["original"]

    _, error, message = defects[0]
    with pytest.raises(error, match=message) as caught:
        api.execute(plan, **call)
    assert type(caught.value) is error
    assert not hasattr(caught.value, "run_record")
    assert call["adapter"].consumed == []
    assert current_run() is None

    if _claimed not in applied:
        _assert_same_run(api.execute(original), api.execute(api.plan()))


_UNREADABLE = RuntimeError("no version")


@pytest.mark.parametrize(
    ("planned", "executed", "accepted"),
    [
        ({}, {}, True),
        # Compared as they are in the run record.
        ({"version_is": lambda: "1"}, {"version_is": lambda: 1}, True),
        ({"version_is": _UNREADABLE}, {"version_is": _UNREADABLE}, True),
        ({"version_is": _UNREADABLE}, {"version_is": lambda: None}, True),
        ({"version_is": lambda: "1"}, {"version_is": lambda: "2"}, False),
        ({"version_is": lambda: "1"}, {"version_is": _UNREADABLE}, False),
        ({"version_is": lambda: None}, {"version_is": lambda: "1"}, False),
        ({"name": "one"}, {"name": "two"}, False),
    ],
)
def test_the_executing_plugin_must_be_the_planning_one(
    api: _Api, planned: Any, executed: Any, accepted: bool
) -> None:
    plan = api.plan(RunContext(), api.planning_adapter(**planned))
    if not accepted:
        with pytest.raises(ValueError, match="another plugin"):
            api.execute(plan, api.adapter(**executed))
        executed = planned
    assert api.execute(plan, api.adapter(**executed)).committed == 4


def test_a_plan_without_context_accepts_any_plugin(api: _Api) -> None:
    result = api.execute(api.plan(), api.adapter(name="other"))
    assert result.run_record.plugin_name == "other"


# ---------------------------------------------------------------------------
# close()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [RunStatus.CANCELLED, RunStatus.FAILED, "cancelled", "failed"],
    ids=repr,
)
@every_member
def test_close_returns_the_record(
    api: _Api, status: Any, derive: Callable[[CrawlPlan[Any]], CrawlPlan[Any]]
) -> None:
    plan = api.plan(RunContext(run_id="mine", labels={"env": "test"}))
    record = derive(plan).close(status=status)

    assert type(record.status) is RunStatus
    assert record.status == status
    assert (record.run_id, record.labels) == ("mine", {"env": "test"})
    assert (record.plugin_name, record.adapter_version) == ("lifecycle", "1")
    assert record.top_ref == _TOP
    assert record.failures == plan.failures
    assert (record.expanded, record.branch_failures) == (4, 1)
    assert (record.roots_started, record.roots_skipped) == (1, 0)
    assert (record.selected, record.consumed, record.skipped) == (0, 0, 0)
    assert record.accounting_complete is True
    assert record.cancel_honoured is False
    assert record.started_at <= plan.failures[0].ts <= record.finished_at
    assert current_run() is None


@pytest.mark.parametrize("status", [RunStatus.CANCELLED, RunStatus.FAILED])
def test_close_gives_the_root_the_same_status(status: RunStatus) -> None:
    run = RunState(_Adapter(), make_identity(None), top_ref=_TOP)
    root = run.start_root(_TOP)
    assert run.close(status).status is status
    assert root.status() is RootStatus(status.value)


@pytest.mark.parametrize("status", ["done", RunStatus.PARTIAL, "", None])
def test_close_refuses_other_statuses(api: _Api, status: Any) -> None:
    plan = api.plan(RunContext())
    with pytest.raises(ValueError, match="'cancelled' or 'failed'"):
        plan.close(status=status)
    assert api.execute(plan).committed == 4
    # Now the claim is checked first.
    with pytest.raises(PlanAlreadyExecutedError):
        plan.close(status=status)


def test_close_checks_the_context_first(api: _Api) -> None:
    plan = api.plan(RunContext())
    changed = replace(plan, context=None)
    with pytest.raises(ValueError, match="CrawlPlan.context is not"):
        changed.close(status=cast(Any, "done"))
    plan.close(status="cancelled")
    with pytest.raises(ValueError, match="CrawlPlan.context is not"):
        changed.close(status="cancelled")


def test_close_refuses_a_plan_without_context(api: _Api) -> None:
    plan = api.plan()
    with pytest.raises(ValueError, match="made with a context"):
        plan.close(status="cancelled")
    assert api.execute(plan).committed == 4


# ---------------------------------------------------------------------------
# Copies
# ---------------------------------------------------------------------------


def test_a_deep_copy_cannot_end_the_run(api: _Api) -> None:
    plan = api.plan(RunContext(run_id="mine"))
    copied = copy.deepcopy(plan)
    with pytest.raises(ValueError, match="CrawlPlan.context is not"):
        api.execute(copied)
    with pytest.raises(ValueError, match="CrawlPlan.context is not"):
        copied.close(status="cancelled")
    assert api.execute(plan).committed == 4


def test_asdict_works_and_claims_nothing(api: _Api) -> None:
    plan = api.plan(RunContext(run_id="mine"))
    data = asdict(plan)
    assert data["context"]["run_id"] == "mine"
    assert len(data["leaves"]) == 4
    assert api.execute(plan).committed == 4


def test_a_plan_with_context_cannot_be_pickled(api: _Api) -> None:
    plan = api.plan(RunContext())
    with pytest.raises(TypeError, match="plan without context="):
        pickle.dumps(plan)
    assert api.execute(plan).committed == 4


def _pickled(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
    return pickle.loads(pickle.dumps(plan))


@pytest.mark.parametrize("duplicate", [copy.deepcopy, _pickled])
def test_copies_of_a_plan_without_context_can_be_executed(
    api: _Api, duplicate: Callable[[CrawlPlan[Any]], CrawlPlan[Any]]
) -> None:
    plan = api.plan()
    copied = duplicate(plan)
    assert copied == plan
    _assert_same_run(api.execute(copied), api.execute(plan))


# ---------------------------------------------------------------------------
# Plans without a context stay reusable
# ---------------------------------------------------------------------------


def test_simultaneous_executions_without_context_are_separate(
    api: _Api,
) -> None:
    plan = api.plan()
    barrier = threading.Barrier(2)

    def wait() -> None:
        barrier.wait(_TIMEOUT)

    def execute() -> RunResult:
        return api.execute(plan, api.adapter(in_consume=wait))

    first, second = _race([execute, execute])

    expected = api.execute(plan)
    _assert_same_run(first, expected)
    _assert_same_run(second, expected)
    ids = {r.run_record.run_id for r in (first, second, expected)}
    assert len(ids) == 3
