# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
# pyright: reportUnknownLambdaType=false, reportPrivateUsage=false
"""Contract tests for cooperative cancellation (ADR-017, part 12).

The token is set at a named event or call, so that each test says which of the
six checkpoints finds it. Every run also goes through the reducer of
``test_events.py``, which rebuilds the run record from the events.
"""

from __future__ import annotations

import asyncio
import copy
import gc
import logging
import pickle
import threading
import weakref
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any, cast

import pytest
from test_events import (
    _CLIENT,
    _LETTERS,
    _TOP,
    _WAYS,
    _asset,
    _Async,
    _AsyncAdapter,
    _AsyncLevel,
    _check_status,
    _facts,
    _key_error,
    _Level,
    _not_ready,
    _observe,
    _Observer,
    _Seen,
    _Sync,
    _wait,
    every_way,
)

import ladon
from ladon import (
    CancellationToken,
    CrawlPlan,
    EmptyDiscovery,
    ExpansionNotReadyError,
    PartialExpansionError,
    PlanAlreadyExecutedError,
    Ref,
    RunConfig,
    RunContext,
    RunCounts,
    RunSnapshot,
    RunStatus,
    exit_code_for,
)
from ladon._accounting import RunState
from ladon.run import make_identity

_ROOTS = (Ref("one"), Ref("two"), Ref("three"))
_RECORD = "record of top"


class _Token(CancellationToken):
    """Tells when a checkpoint has found it set."""

    def __init__(self) -> None:
        super().__init__()
        self.honoured = asyncio.Event()

    @property
    def cancelled(self) -> bool:
        if super().cancelled:
            self.honoured.set()
        return super().cancelled


@pytest.fixture(params=[_Sync, _Async], ids=["sync", "async"])
def api(request: pytest.FixtureRequest) -> _Sync:
    return request.param()


def _run(
    api: _Sync,
    way: str,
    at: str,
    *,
    acts: dict[str, Any] | None = None,
    roots: Sequence[Ref] = (_TOP,),
    adapter: Any = None,
    **kwargs: Any,
) -> _Seen:
    """Run with a token that is set at ``at``, and check the events.

    ``at`` is an event type, with the URL of the event's ref if there are
    several, or ``"act <key>"`` for the time of that act of the adapter.
    """
    token = CancellationToken()
    kind, _, where = at.partition(" ")
    acts = dict(acts or {})
    if kind == "act":
        then = acts.get(where)

        def cancel_first() -> Any:
            token.cancel()
            return then() if callable(then) else then

        acts[where] = cancel_first

    def act(event: Any) -> None:
        if event.type == kind and where in (
            "",
            getattr(event, "ref", _TOP).url,
        ):
            token.cancel()

    if adapter is None:
        adapter = api.adapter(acts=acts, roots=roots)
    seen = _observe(
        api.run, way, adapter, _Observer(act), cancel=token, **kwargs
    )
    assert token.cancelled, "never set"
    _check_status(seen)
    return seen


def _letters(seen: _Seen) -> str:
    return "".join(_LETTERS[event_type] for event_type in seen.types)


def _counts(record: RunSnapshot) -> dict[str, int | None]:
    """The counts that are not 0."""
    counts = {f.name: getattr(record, f.name) for f in fields(RunCounts)}
    return {name: count for name, count in counts.items() if count != 0}


def _outcomes(seen: _Seen) -> list[str]:
    return [e.outcome for e in seen.events if e.type == "leaf_finished"]


def _assert_cancelled(seen: _Seen) -> None:
    record = seen.record
    assert record.cancel_honoured is True
    assert record.accounting_complete is True
    assert record.status is RunStatus.CANCELLED
    assert exit_code_for(record.status) == 4


# ---------------------------------------------------------------------------
# The six checkpoints, and what comes back from each
# ---------------------------------------------------------------------------

_BRANCH = {"top/a": lambda: PartialExpansionError("cut")}


@dataclass(frozen=True)
class _Single:
    """A stopped run of ``top``, which has four leaves."""

    way: str
    at: str
    letters: str
    counts: dict[str, int | None]
    record: str | None = _RECORD
    acts: dict[str, Any] = field(default_factory=dict[str, Any])
    failures: int = 0
    root_honoured: bool = True


_UNEXPANDED: dict[str, int | None] = {"roots_started": 1, "expanded": None}
_EXPANDED: dict[str, int | None] = {"roots_started": 1, "expanded": 4}
_ALL_SKIPPED: dict[str, int | None] = {**_EXPANDED, "selected": 4, "skipped": 4}
_ONE_DONE: dict[str, int | None] = {
    **_EXPANDED,
    "selected": 4,
    "consumed": 1,
    "committed": 1,
    "skipped": 3,
}
_FOUND_TWO: dict[str, int | None] = {
    "roots_started": 1,
    "expanded": 2,
    "branch_failures": 1,
}

_SINGLE = {
    "crawl 5": _Single(
        "crawl", "run_started", "SE", {}, None, root_honoured=False
    ),
    "crawl 2": _Single("crawl", "root_started", "SRrE", _UNEXPANDED, None),
    "crawl 4": _Single("crawl", "act top/b", "SRrE", _EXPANDED),
    "crawl 4 branch": _Single(
        "crawl", "failure", "SRfrE", _FOUND_TWO, acts=_BRANCH, failures=1
    ),
    "crawl 6 first": _Single(
        "crawl", "leaf_phase_started", "SRLllllrE", _ALL_SKIPPED
    ),
    "crawl 6 second": _Single(
        "crawl", "leaf_finished top/a/1", "SRLllllrE", _ONE_DONE
    ),
    "crawl 6 in the sink": _Single(
        "crawl", "act top/a/1", "SRLllllrE", _ONE_DONE
    ),
    "crawl 6 in the callback": _Single(
        "crawl", "act callback top/a/1", "SRLllllrE", _ONE_DONE
    ),
    "planning 5": _Single(
        "planning", "run_started", "SE", {}, None, root_honoured=False
    ),
    "planning 2": _Single(
        "planning", "root_started", "SRrE", _UNEXPANDED, None
    ),
    "planning 4": _Single("planning", "planning_completed", "SRPrE", _EXPANDED),
    "planning 4 in the expander": _Single(
        "planning", "act top/b", "SRPrE", _EXPANDED
    ),
    "planning 4 branch": _Single(
        "planning", "failure", "SRfPrE", _FOUND_TWO, acts=_BRANCH, failures=1
    ),
    "contextual 6 first": _Single(
        "contextual", "leaf_phase_started", "SRPLllllrE", _ALL_SKIPPED
    ),
    "contextual 6 second": _Single(
        "contextual", "leaf_finished top/a/1", "SRPLllllrE", _ONE_DONE
    ),
    "context-free 5": _Single(
        "context-free", "run_started", "SE", {}, root_honoured=False
    ),
    # The branch failure is still in the plan. No root has it.
    "context-free 5 branch": _Single(
        "context-free",
        "run_started",
        "SE",
        {},
        acts=_BRANCH,
        root_honoured=False,
    ),
    "context-free 6 first": _Single(
        "context-free", "root_started", "SRLllllrE", _ALL_SKIPPED
    ),
    "context-free 6 second": _Single(
        "context-free", "leaf_finished top/a/1", "SRLllllrE", _ONE_DONE
    ),
}


@pytest.mark.parametrize("case", _SINGLE.values(), ids=_SINGLE)
def test_single_root(api: _Sync, case: _Single) -> None:
    seen = _run(api, case.way, case.at, acts=case.acts)
    assert seen.error is None
    _assert_cancelled(seen)
    assert _letters(seen) == case.letters
    assert _counts(seen.record) == case.counts
    assert seen.result.record == case.record
    assert len(seen.result.failures) == case.failures
    assert seen.record.failures == seen.result.failures
    ended = [e for e in seen.events if e.type == "root_finished"]
    for event in ended:
        assert event.status is RunStatus.CANCELLED
        assert event.counts.cancel_honoured is True
    assert bool(ended) is case.root_honoured
    if case.way == "planning":
        assert seen.result.leaves == ()
    else:
        for name in ("committed", "leaves_consumed"):
            assert getattr(seen.result, name) == case.counts.get("committed", 0)
        assert seen.result.leaves_failed == 0


@dataclass(frozen=True)
class _Several:
    """A stopped plugin run of ``one``, ``two`` and ``three``."""

    at: str
    letters: str
    counts: dict[str, int | None]
    statuses: str
    # How many leaves were committed, for each root in ``results``.
    results: dict[str, int] = field(default_factory=dict[str, int])
    acts: dict[str, Any] = field(default_factory=dict[str, Any])


def _two_then_error() -> Any:
    yield from _ROOTS[:2]
    raise KeyError("page 2")


def _leaves(committed: int, skipped: int) -> dict[str, int | None]:
    selected = committed + skipped
    counts = {
        "expanded": selected,
        "selected": selected,
        "committed": committed,
        "consumed": committed,
        "skipped": skipped,
    }
    return {name: count for name, count in counts.items() if count}


def _roots(started: int) -> dict[str, int | None]:
    counts = {"discovered": 3, "roots_started": started}
    return {
        name: count
        for name, count in {**counts, "roots_skipped": 3 - started}.items()
        if count
    }


_ONE = "RLllllr"
_PLUGIN = {
    "1": _Several("run_started", "SE", {}, ""),
    "3": _Several(
        "discovery_completed", "SDE", _roots(0), "skipped skipped skipped"
    ),
    "3 in discover": _Several(
        "act discover",
        "SDE",
        _roots(0),
        "skipped skipped skipped",
        acts={"discover": _ROOTS},
    ),
    "3 failed": _Several(
        "discovery_failed",
        "SXE",
        {"discovered": 2},
        "",
        acts={"discover": _two_then_error},
    ),
    "5": _Several(
        "root_finished one",
        f"SD{_ONE}E",
        {**_roots(1), **_leaves(4, 0)},
        "done skipped skipped",
        {"one": 4},
    ),
    "2 first": _Several(
        "root_started one",
        "SDRrE",
        {**_roots(1), "expanded": None},
        "cancelled skipped skipped",
    ),
    "2": _Several(
        "root_started two",
        f"SD{_ONE}RrE",
        {**_roots(2), **_leaves(4, 0), "expanded": None},
        "done cancelled skipped",
        {"one": 4},
    ),
    "4": _Several(
        "act two/b",
        f"SD{_ONE}RrE",
        {**_roots(2), **_leaves(4, 0), "expanded": 8},
        "done cancelled skipped",
        {"one": 4, "two": 0},
    ),
    "6 first": _Several(
        "leaf_phase_started",
        f"SD{_ONE}E",
        {**_roots(1), **_leaves(0, 4)},
        "cancelled skipped skipped",
        {"one": 0},
    ),
    "6": _Several(
        "leaf_finished two/a/2",
        f"SD{_ONE}{_ONE}E",
        {**_roots(2), **_leaves(6, 2)},
        "done cancelled skipped",
        {"one": 4, "two": 2},
    ),
    "6 last root": _Several(
        "leaf_finished three/a/1",
        f"SD{_ONE}{_ONE}{_ONE}E",
        {**_roots(3), **_leaves(9, 3)},
        "done done cancelled",
        {"one": 4, "two": 4, "three": 1},
    ),
}


@pytest.mark.parametrize("case", _PLUGIN.values(), ids=_PLUGIN)
def test_plugin(api: _Sync, case: _Several) -> None:
    seen = _run(api, "plugin", case.at, acts=case.acts, roots=_ROOTS)
    result = seen.result
    _assert_cancelled(seen)
    assert _letters(seen) == case.letters
    assert _counts(seen.record) == case.counts
    assert [root.status.value for root in result.roots] == case.statuses.split()
    assert [ref.url for ref in result.top_refs] == list(case.results)
    assert [r.committed for r in result.results] == [*case.results.values()]
    records = [f"record of {url}" for url in case.results]
    assert [r.record for r in result.results] == records
    with_record = [r.ref.url for r in result.roots if r.record is not None]
    assert with_record == list(case.results)
    stages = [failure.stage for failure in seen.record.failures]
    assert stages == (["discover"] if "X" in case.letters else [])


def test_expander_record_may_be_none(api: _Sync) -> None:
    """A root belongs to the results because it was expanded."""

    class Adapter(api.adapter):
        @property
        def expanders(self) -> Any:
            return tuple(_Nameless(level) for level in super().expanders)

    @dataclass(frozen=True)
    class _Nameless:
        level: Any

        def expand(self, ref: Ref, client: object) -> Any:
            if isinstance(self.level, _AsyncLevel):
                return self._expand(self.level, ref)
            return replace(self.level.expand(ref, client), record=None)

        async def _expand(self, level: _AsyncLevel, ref: Ref) -> Any:
            return replace(await level.expand(ref, None), record=None)

    seen = _run(api, "plugin", "leaf_phase_started", adapter=Adapter())
    assert seen.result.top_refs == (_TOP,)
    assert [r.record for r in seen.result.results] == [None]


# ---------------------------------------------------------------------------
# When the token counts
# ---------------------------------------------------------------------------


@every_way
@pytest.mark.parametrize(
    "at",
    [
        "act top/b/2",
        "act callback top/b/2",
        "leaf_finished top/b/2",
        "root_finished",
        "run_finished",
    ],
)
def test_set_after_the_last_checkpoint(api: _Sync, way: str, at: str) -> None:
    seen = _run(api, way, at)
    assert seen.record.cancel_honoured is False
    assert seen.record.status is RunStatus.DONE
    assert seen.record.committed == 4


def _plan_and_cancel(
    api: _Sync, derive: Callable[[CrawlPlan[Any]], CrawlPlan[Any]]
) -> _Seen:
    """Set the token between planning and execution."""
    token = CancellationToken()

    def cancel(plan: CrawlPlan[Any]) -> CrawlPlan[Any]:
        token.cancel()
        return derive(plan)

    return _observe(
        api.run,
        "contextual",
        api.adapter(),
        _Observer(),
        cancel=token,
        derive=cancel,
    )


def test_set_between_planning_and_execution(api: _Sync) -> None:
    seen = _plan_and_cancel(api, lambda plan: plan)
    _assert_cancelled(seen)
    assert _letters(seen) == "SRPLllllrE"
    assert seen.record.skipped == 4


def test_execution_without_leaves_has_no_checkpoint(api: _Sync) -> None:
    seen = _plan_and_cancel(api, lambda plan: plan.excluding(lambda ref: True))
    assert _letters(seen) == "SRPLrE"
    assert seen.record.cancel_honoured is False
    assert seen.record.status is RunStatus.DONE


@pytest.mark.parametrize("way", ["crawl", "plugin", "planning"])
def test_expansion_without_leaves_is_cancelled(api: _Sync, way: str) -> None:
    is_async = api.adapter is _AsyncAdapter

    class Childless(api.adapter):
        @property
        def expanders(self) -> Any:
            level = _Level(self, ())
            return (_AsyncLevel(level) if is_async else level,)

    token = CancellationToken()
    adapter = Childless(acts={"top": token.cancel})
    seen = _observe(api.run, way, adapter, _Observer(), cancel=token)
    _assert_cancelled(seen)
    assert seen.record.expanded == 0


@pytest.mark.parametrize("found", [(), EmptyDiscovery("holiday")])
def test_discovery_without_refs_is_cancelled(api: _Sync, found: Any) -> None:
    acts = {"discover": lambda: found}
    seen = _run(api, "plugin", "discovery_completed", acts=acts)
    _assert_cancelled(seen)
    assert _letters(seen) == "SDE"


@pytest.mark.parametrize(
    ("act", "outcome", "status"),
    [(_not_ready, "deferred", "not_ready"), (_asset, "failed", "failed")],
)
@pytest.mark.parametrize("way", ["crawl", "contextual", "context-free"])
def test_latch_comes_before_the_token(
    api: _Sync, way: str, act: Any, outcome: str, status: str
) -> None:
    acts = {"top/a/1": act}
    seen = _run(api, way, "leaf_finished top/a/1", acts=acts, leaf_limit=2)
    assert type(seen.error) is type(act())
    assert _outcomes(seen) == [outcome, "skipped"]
    assert seen.record.cancel_honoured is False
    assert seen.record.status == status


def test_latched_root_then_the_token_refuses_the_next(api: _Sync) -> None:
    acts = {"one/a/1": _not_ready}
    at = "leaf_finished one/a/1"
    seen = _run(api, "plugin", at, acts=acts, roots=_ROOTS, leaf_limit=2)
    _assert_cancelled(seen)
    (ended,) = [e for e in seen.events if e.type == "root_finished"]
    assert ended.counts.cancel_honoured is False
    statuses = [root.status.value for root in seen.result.roots]
    assert statuses == ["not_ready", "skipped", "skipped"]
    assert seen.result.results == ()


def test_stopped_planning_reads_the_token_no_more(api: _Sync) -> None:
    reads: list[bool] = []

    class Token(CancellationToken):
        """Counts its reads."""

        @property
        def cancelled(self) -> bool:
            reads.append(super().cancelled)
            return super().cancelled

    token = Token()

    def act(event: Any) -> None:
        if event.type == "root_started":
            token.cancel()

    observer = _Observer(act)
    seen = _observe(api.run, "planning", api.adapter(), observer, cancel=token)
    _assert_cancelled(seen)
    assert reads == [False, True]


# ---------------------------------------------------------------------------
# Leaves in flight
# ---------------------------------------------------------------------------


def test_admitted_leaves_finish() -> None:
    token = _Token()
    urls = ["top/a/1", "top/a/2", "top/b/1"]

    def consume(url: str) -> Callable[[], Any]:
        async def act() -> str:
            # All three are in the sink when the token is set.
            async with asyncio.timeout(5):
                await barrier.wait()
            if url == urls[0]:
                token.cancel()
            else:
                # Still in the sink when a checkpoint has found it set.
                async with asyncio.timeout(5):
                    await token.honoured.wait()
            return f"record of {url}"

        return act

    barrier = asyncio.Barrier(3)
    adapter = _AsyncAdapter(acts={url: consume(url) for url in urls})
    seen = _observe(
        _Async().run,
        "crawl",
        adapter,
        _Observer(),
        cancel=token,
        async_concurrency=3,
    )
    _assert_cancelled(seen)
    assert _outcomes(seen) == ["committed"] * 3 + ["skipped"]
    assert adapter.consumed == urls
    called = [url for kind, url in adapter.leaves if kind == "callback"]
    assert sorted(called) == urls


@pytest.mark.parametrize("error", [KeyboardInterrupt, asyncio.CancelledError])
def test_reading_the_token_raises_in_a_worker(
    error: type[BaseException],
) -> None:
    armed: list[bool] = []

    class Token(CancellationToken):
        """Raises the first time it is read once armed."""

        @property
        def cancelled(self) -> bool:
            if armed:
                armed.clear()
                raise error()
            return super().cancelled

    def arm(event: Any) -> None:
        if event.type == "leaf_phase_started":
            armed.append(True)

    adapter = _AsyncAdapter()
    seen = _observe(
        _Async().run, "crawl", adapter, _Observer(arm), cancel=Token()
    )
    _check_status(seen)
    assert type(seen.error) is error
    assert adapter.consumed == []
    assert seen.record.accounting_complete is False


@pytest.mark.parametrize(
    ("act", "status"),
    [
        (_asset, "failed"),
        (_not_ready, "cancelled"),
        (KeyboardInterrupt, "cancelled"),
    ],
)
def test_admitted_leaf_raises_after_the_stop(act: Any, status: str) -> None:
    token = _Token()
    in_sink = asyncio.Event()

    async def first() -> str:
        async with asyncio.timeout(5):
            await in_sink.wait()
        token.cancel()
        return "record"

    async def late() -> None:
        in_sink.set()
        async with asyncio.timeout(5):
            await token.honoured.wait()
        raise act()

    adapter = _AsyncAdapter(acts={"top/a/1": first, "top/a/2": late})
    seen = _observe(
        _Async().run,
        "crawl",
        adapter,
        _Observer(),
        cancel=token,
        async_concurrency=2,
    )
    _check_status(seen)
    assert type(seen.error) is type(act())
    assert seen.record.cancel_honoured is True
    assert seen.record.status == status
    complete = act is not KeyboardInterrupt
    assert seen.record.accounting_complete is complete
    assert adapter.consumed == ["top/a/1", "top/a/2"]
    assert (seen.record.committed, seen.record.skipped) == (1, 2)


# ---------------------------------------------------------------------------
# Precedence
# ---------------------------------------------------------------------------


def test_all_attempted_leaves_failed(api: _Sync) -> None:
    acts = {"top/a/1": _key_error}
    seen = _run(api, "crawl", "leaf_finished top/a/1", acts=acts)
    _assert_cancelled(seen)
    assert (seen.record.failed, seen.record.skipped) == (1, 3)
    assert seen.result.leaves_failed == 1


@pytest.mark.parametrize("way", ["crawl", "plugin", "planning"])
@pytest.mark.parametrize("where", ["top", "top/b"])
def test_expansion_error_wins_over_the_return(
    api: _Sync, way: str, where: str
) -> None:
    seen = _run(api, way, f"act {where}", acts={where: _key_error})
    assert type(seen.error) is KeyError
    assert _letters(seen).endswith("RfrE")
    assert seen.record.cancel_honoured is True
    assert seen.record.status is RunStatus.FAILED
    assert seen.events[-2].status is RunStatus.FAILED


@pytest.mark.parametrize("way", ["crawl", "planning"])
def test_not_ready_expansion_still_propagates(api: _Sync, way: str) -> None:
    acts = {"top/b": _not_ready}
    seen = _run(api, way, "act top/b", acts=acts)
    assert type(seen.error) is ExpansionNotReadyError
    _assert_cancelled(seen)
    assert seen.record.roots_not_ready == 1


def test_not_ready_root_of_a_plugin(api: _Sync) -> None:
    acts = {"one/b": _not_ready}
    seen = _run(api, "plugin", "act one/b", acts=acts, roots=_ROOTS)
    _assert_cancelled(seen)
    assert seen.record.roots_not_ready == 1
    assert seen.result.results == seen.result.top_refs == ()
    first, *others = [root.status.value for root in seen.result.roots]
    assert (first, others) == ("cancelled", ["skipped", "skipped"])


@pytest.mark.parametrize("where", ["top/b", "top/a/2"])
def test_interruption_and_token(api: _Sync, where: str) -> None:
    acts = {where: KeyboardInterrupt}
    seen = _run(api, "crawl", f"act {where}", acts=acts)
    assert type(seen.error) is KeyboardInterrupt
    assert seen.record.cancel_honoured is False
    assert seen.record.accounting_complete is False
    assert seen.record.status is RunStatus.CANCELLED


def test_interrupted_end_of_a_stopped_planning(api: _Sync) -> None:
    """The run ends while planning returns, and its error must get out."""
    stop = KeyboardInterrupt()
    token = CancellationToken()
    token.cancel()

    def act(event: Any) -> None:
        if event.type == "run_finished":
            raise stop

    observer = _Observer(act)
    seen = _observe(api.run, "planning", api.adapter(), observer, cancel=token)
    assert seen.error is stop
    assert _letters(seen) == "SE"


# ---------------------------------------------------------------------------
# The plan of a stopped planning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "record", "expanded", "failures"),
    [
        ("run_started", None, None, 0),
        ("root_started", None, None, 0),
        ("planning_completed", _RECORD, 2, 1),
    ],
    ids=["5", "2", "4"],
)
def test_finished_plan(
    api: _Sync,
    at: str,
    record: str | None,
    expanded: int | None,
    failures: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[weakref.ref[RunState]] = []
    begin = RunState.begin

    def spy(run: RunState) -> None:
        runs.append(weakref.ref(run))
        begin(run)

    monkeypatch.setattr(RunState, "begin", spy)
    seen = _run(api, "planning", at, acts=_BRANCH)
    plan = cast(CrawlPlan[Any], seen.result)
    assert plan.leaves == ()
    assert plan.record == record
    assert plan.top_ref is _TOP
    assert plan.expanded == expanded
    assert len(plan.failures) == failures
    gc.collect()
    assert [run() for run in runs] == [None]

    adapter = cast(Any, api.adapter())
    before = list(seen.events)
    for same in (
        plan,
        plan.excluding(lambda ref: False),
        plan.limited_to(1),
        copy.copy(plan),
        replace(plan, leaves=(Ref("x"),)),
    ):
        assert same.run_record is seen.record
        with pytest.raises(PlanAlreadyExecutedError, match="while planning"):
            _wait(api.functions[3](same, adapter, _CLIENT, RunConfig()))
        with pytest.raises(PlanAlreadyExecutedError):
            same.close(status="cancelled")
    assert adapter.consumed == []
    assert seen.events == before


# ---------------------------------------------------------------------------
# The token
# ---------------------------------------------------------------------------


def test_names_are_exported() -> None:
    assert "CancellationToken" in ladon.__all__
    assert "CancellationToken" in ladon.run.__all__


def test_token_is_set_once_and_for_all() -> None:
    token = CancellationToken()
    assert token.cancelled is False
    token.cancel()
    token.cancel()
    assert token.cancelled is True
    with pytest.raises(AttributeError):
        cast(Any, token).cancelled = False


def test_context_with_a_token() -> None:
    token = CancellationToken()
    context = RunContext(run_id="r", cancel=token)
    assert RunContext().cancel is None
    hash(context)  # Must not raise.
    assert replace(context, attempt=2).cancel is token
    assert not hasattr(make_identity(context), "cancel")


@pytest.mark.parametrize(
    "cancel", [threading.Event(), False, CancellationToken]
)
def test_other_types_are_refused(cancel: Any) -> None:
    with pytest.raises(TypeError, match="cancel must be a CancellationToken"):
        RunContext(cancel=cancel)


def test_copy_is_the_token_itself() -> None:
    token = CancellationToken()
    context = RunContext(cancel=token)
    assert copy.copy(token) is token
    assert copy.deepcopy(token) is token
    assert copy.deepcopy(context).cancel is token
    assert asdict(context)["cancel"] is token


def test_pickling_is_refused() -> None:
    token = CancellationToken()
    for value in (token, RunContext(cancel=token)):
        with pytest.raises(TypeError, match="cannot be pickled"):
            pickle.dumps(value)


def test_set_from_another_thread(api: _Sync) -> None:
    token = CancellationToken()

    def cancel() -> None:
        thread = threading.Thread(target=token.cancel)
        thread.start()
        thread.join()

    adapter = api.adapter(acts={"top/a/2": cancel})
    seen = _observe(api.run, "crawl", adapter, _Observer(), cancel=token)
    _assert_cancelled(seen)
    assert (seen.record.committed, seen.record.skipped) == (2, 2)


@pytest.mark.parametrize("way", ["crawl", "plugin", "planning", "context-free"])
def test_set_before_the_runs_that_share_it(api: _Sync, way: str) -> None:
    token = CancellationToken()
    token.cancel()
    adapter = api.adapter()
    for _ in range(2):
        seen = _observe(api.run, way, adapter, _Observer(), cancel=token)
        _assert_cancelled(seen)
        assert _letters(seen) == "SE"
    assert adapter.consumed == []


# ---------------------------------------------------------------------------
# Log lines
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("way", "at", "cancelled", "finished"),
    [
        ("crawl", "run_started", ["run"], 0),
        ("crawl", "root_started", ["run_crawl"], 0),
        ("crawl", "leaf_phase_started", ["run_crawl"], 0),
        ("planning", "run_started", ["run"], 0),
        ("planning", "root_started", ["plan_crawl"], 0),
        ("planning", "planning_completed", ["plan_crawl"], 0),
        ("contextual", "leaf_phase_started", ["execute_plan"], 1),
        ("context-free", "run_started", ["run"], 1),
        ("plugin", "run_started", ["run"], 0),
        ("plugin", "discovery_completed", ["run"], 0),
        ("plugin", "root_finished", ["run"], 1),
        ("plugin", "root_started", ["run_crawl", "run"], 0),
    ],
)
def test_log_lines(
    api: _Sync,
    way: str,
    at: str,
    cancelled: list[str],
    finished: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="ladon")
    _run(api, way, at, roots=_ROOTS if way == "plugin" else (_TOP,))
    lines = [
        (r.getMessage().removeprefix("async_").replace("_sync", ""), r)
        for r in caplog.records
    ]
    stops = [(line, r) for line, r in lines if line.endswith(" cancelled")]
    assert [line for line, _ in stops] == [f"{w} cancelled" for w in cancelled]
    assert {r.levelno for _, r in stops} == {logging.INFO}
    assert {r.__dict__["plugin"] for _, r in stops} == {"events"}
    ends = [line for line, _ in lines if line.endswith(" finished")]
    assert len(ends) == finished


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize("act", [None, _key_error, _not_ready, _asset])
def test_a_token_never_set_changes_nothing(
    api: _Sync, way: str, act: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="ladon")
    runs: list[tuple[Any, ...]] = []
    for token in (None, CancellationToken()):
        caplog.clear()
        adapter = api.adapter(acts={"top/a/2": act})
        seen = _observe(api.run, way, adapter, _Observer(), cancel=token)
        assert seen.record.cancel_honoured is False
        runs.append(
            (
                seen.result,
                type(seen.error),
                _facts(seen.record),
                seen.types,
                [r.getMessage() for r in caplog.records],
            )
        )
    assert runs[0] == runs[1]
