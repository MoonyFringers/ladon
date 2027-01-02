# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
# pyright: reportUnknownLambdaType=false
"""Contract tests for structured failures (ADR-017) in all runner functions."""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import pickle
import sys
import time
import warnings
from collections.abc import Callable, Sequence
from dataclasses import asdict, astuple, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

import ladon
import ladon.cli
from ladon import (
    AssetDownloadError,
    ChildListUnavailableError,
    CircuitOpenError,
    CrawlFailure,
    CrawlPlan,
    Expansion,
    ExpansionNotReadyError,
    InputDataError,
    LeafUnavailableError,
    PartialExpansionError,
    PluginRunResult,
    RateLimitedError,
    Ref,
    RequestTimeoutError,
    RobotsBlockedError,
    RunConfig,
    RunContext,
    RunResult,
    RunSnapshot,
    RunStatus,
    TransientNetworkError,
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
from ladon.run import make_failure

_CLIENT = cast(Any, None)
_CONFIG = RunConfig()
_TOP = Ref("top")


def _no_errors() -> dict[str, BaseException]:
    return {}


def _no_calls() -> list[str]:
    return []


@dataclass(frozen=True)
class _Level:
    owner: _Adapter
    names: tuple[str, ...]

    def expand(self, ref: Ref, client: object) -> Expansion:
        self.owner.calls.append(ref.url)
        if (error := self.owner.expand_errors.get(ref.url)) is not None:
            raise error
        return Expansion(
            record=f"record of {ref.url}",
            child_refs=tuple(Ref(f"{ref.url}/{name}") for name in self.names),
        )


@dataclass(frozen=True)
class _AsyncLevel(_Level):
    async def expand(self, ref: Ref, client: object) -> Expansion:  # type: ignore[override]
        return super().expand(ref, client)


@dataclass
class _Adapter:
    """Tree with three expanders: top -> a, b -> 1, 2 -> x, y."""

    expand_errors: dict[str, BaseException] = field(default_factory=_no_errors)
    consume_errors: dict[str, BaseException] = field(default_factory=_no_errors)
    callback_errors: dict[str, BaseException] = field(
        default_factory=_no_errors
    )
    calls: list[str] = field(default_factory=_no_calls)
    name: str = "failures"
    level: type[_Level] = _Level

    @property
    def source(self) -> Any:
        return self

    @property
    def expanders(self) -> Any:
        return tuple(
            self.level(self, names)
            for names in (("a", "b"), ("1", "2"), ("x", "y"))
        )

    @property
    def sink(self) -> Any:
        return self

    def discover(self, client: object) -> Sequence[Ref]:
        return (_TOP,)

    def consume(self, ref: Ref, client: object) -> str:
        self.calls.append(ref.url)
        if (error := self.consume_errors.get(ref.url)) is not None:
            raise error
        return ref.url

    def callback(self, record: str, other: object) -> None:
        if (error := self.callback_errors.get(record)) is not None:
            raise error


@dataclass
class _AsyncAdapter(_Adapter):
    level: type[_Level] = _AsyncLevel

    async def discover(self, client: object) -> Sequence[Ref]:  # type: ignore[override]
        return super().discover(client)

    async def consume(self, ref: Ref, client: object) -> str:  # type: ignore[override]
        await asyncio.sleep(0)
        return super().consume(ref, client)

    async def callback(self, record: str, other: object) -> None:  # type: ignore[override]
        super().callback(record, other)


class _Sync:
    adapter: type[_Adapter] = _Adapter

    def crawl(self, a: Any) -> RunResult:
        return run_crawl(_TOP, a, _CLIENT, _CONFIG, a.callback)

    def plugin(self, a: Any) -> PluginRunResult:
        return run_plugin(a, _CLIENT, _CONFIG, a.callback)

    def plan(self, a: Any, **kwargs: Any) -> CrawlPlan[Any]:
        return plan_crawl_sync(_TOP, a, _CLIENT, **kwargs)

    def execute(self, plan: CrawlPlan[Any], a: Any, **kwargs: Any) -> RunResult:
        return execute_plan_sync(
            plan, a, _CLIENT, _CONFIG, a.callback, **kwargs
        )


class _Async(_Sync):
    adapter = _AsyncAdapter

    def crawl(self, a: Any) -> RunResult:
        return asyncio.run(
            async_run_crawl(_TOP, a, _CLIENT, _CONFIG, a.callback)
        )

    def plugin(self, a: Any) -> PluginRunResult:
        return asyncio.run(async_run_plugin(a, _CLIENT, _CONFIG, a.callback))

    def plan(self, a: Any, **kwargs: Any) -> CrawlPlan[Any]:
        return asyncio.run(plan_crawl(_TOP, a, _CLIENT, **kwargs))

    def execute(self, plan: CrawlPlan[Any], a: Any, **kwargs: Any) -> RunResult:
        return asyncio.run(
            execute_plan(plan, a, _CLIENT, _CONFIG, a.callback, **kwargs)
        )


@pytest.fixture(params=[_Sync, _Async], ids=["sync", "async"])
def api(request: pytest.FixtureRequest) -> _Sync:
    return request.param()


_TS = datetime(2026, 1, 2, tzinfo=UTC)
_BRANCH = CrawlFailure(
    stage="expand",
    ref="b",
    parent_ref="top",
    exc_type="PartialExpansionError",
    message="page 2 missing",
    reason_category="crawler_structural",
    retryable=True,
    ts=_TS,
    branch_isolated=True,
)


def _expected(
    stage: Any, ref: str, parent: str | None, exc: BaseException, **extra: Any
) -> CrawlFailure:
    fields: dict[str, Any] = {
        "reason_category": "crawler_structural",
        "retryable": False,
        **extra,
    }
    return CrawlFailure(
        stage=stage,
        ref=Ref(ref),
        parent_ref=None if parent is None else Ref(parent),
        exc_type=type(exc).__name__,
        message=str(exc),
        ts=_TS,
        **fields,
    )


def _failing_everywhere(api: _Sync) -> tuple[_Adapter, list[CrawlFailure]]:
    """An adapter failing at every stage, and its crawl failures."""
    second = PartialExpansionError("page 2 missing")
    third = ChildListUnavailableError("bad html")
    third.__cause__ = RequestTimeoutError("slow")
    gone = LeafUnavailableError("gone")
    unsaved = OSError("disk full")
    adapter = api.adapter(
        expand_errors={"top/b": second, "top/a/2": third},
        consume_errors={"top/a/1/x": gone},
        callback_errors={"top/a/1/y": unsaved},
    )
    return adapter, [
        _expected("expand", "top/b", "top", second, branch_isolated=True),
        _expected(
            "expand",
            "top/a/2",
            "top/a",
            third,
            branch_isolated=True,
            retryable=True,
        ),
        _expected("consume", "top/a/1/x", "top/a/1", gone),
        _expected("callback", "top/a/1/y", "top/a/1", unsaved),
    ]


# ---------------------------------------------------------------------------
# What the runners report
# ---------------------------------------------------------------------------


def test_names_are_exported() -> None:
    names = {"CrawlFailure", "InputDataError"}
    assert names <= set(ladon.__all__)
    assert names <= set(ladon.run.__all__)


def test_crawl_reports_every_stage(api: _Sync) -> None:
    adapter, expected = _failing_everywhere(api)
    before = datetime.now(UTC)
    result = api.crawl(adapter)

    assert list(result.failures) == expected
    assert result.errors == (
        f"expander branch '{Ref('top/b')}': page 2 missing",
        f"expander branch '{Ref('top/a/2')}': bad html",
        "ref[0] consume failed: gone",
        "ref[1] callback failed: disk full",
    )
    for failure in result.failures:
        assert failure.ts.utcoffset() == timedelta(0)
        assert before <= failure.ts <= datetime.now(UTC)


def test_plugin_run_has_failures_on_each_root(api: _Sync) -> None:
    adapter, expected = _failing_everywhere(api)
    result = api.plugin(adapter)
    assert list(result.results[0].failures) == expected
    assert not hasattr(result, "failures")


@pytest.mark.parametrize("context", [None, RunContext(run_id="r")])
def test_plan_and_execute_report_every_stage(
    api: _Sync, context: RunContext | None
) -> None:
    adapter, expected = _failing_everywhere(api)
    plan = api.plan(adapter, context=context)
    assert list(plan.failures) == expected[:2]

    result = api.execute(plan, adapter)
    assert result.failures[:2] == plan.failures
    assert [f.ts for f in result.failures[:2]] == [f.ts for f in plan.failures]
    assert list(result.failures[2:]) == [
        replace(failure, parent_ref=None) for failure in expected[2:]
    ]
    assert len(result.errors) == len(result.failures)


def test_first_level_leaves_have_top_ref_as_parent() -> None:
    adapter = _Adapter(consume_errors={"top/a": KeyError("price")})
    single = SimpleNamespace(
        name="single", expanders=adapter.expanders[:1], sink=adapter
    )
    result = run_crawl(_TOP, cast(Any, single), _CLIENT, _CONFIG)
    assert list(result.failures) == [
        _expected("consume", "top/a", "top", KeyError("price"))
    ]


def test_clean_run_has_no_failures(api: _Sync) -> None:
    assert api.crawl(api.adapter()).failures == ()


def test_same_outcome_compares_equal(api: _Sync) -> None:
    first = api.crawl(_failing_everywhere(api)[0])
    second = api.crawl(_failing_everywhere(api)[0])
    assert first.failures[0].ts != second.failures[0].ts
    assert first == second
    assert hash(first) == hash(second)


@pytest.mark.parametrize(
    "change", [{"retryable": False}, {"ref": "other"}], ids=["retryable", "ref"]
)
def test_different_failures_compare_unequal(change: dict[str, Any]) -> None:
    other = replace(_BRANCH, **change)
    assert other != _BRANCH
    assert replace(_RESULT, failures=(other,)) != _RESULT


@pytest.mark.parametrize("planned", [False, True])
def test_async_failures_are_in_source_order_with_their_own_time(
    planned: bool,
) -> None:
    finished: list[datetime] = []

    class Slow(_AsyncAdapter):
        async def consume(self, ref: Ref, client: object) -> str:  # type: ignore[override]
            if ref.url == "top/a/1/x":
                await asyncio.sleep(0.02)
                finished.append(datetime.now(UTC))
            raise LeafUnavailableError(ref.url)

    api, adapter = _Async(), Slow()
    if planned:
        result = api.execute(api.plan(adapter), adapter)
    else:
        result = api.crawl(adapter)
    failures = result.failures
    assert [failure.message for failure in failures][:2] == [
        "top/a/1/x",
        "top/a/1/y",
    ]
    assert failures[1].ts < finished[0] <= failures[0].ts


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("expand_errors", {"top": InputDataError("bad")}),
        ("expand_errors", {"top/b": InputDataError("bad")}),
        ("expand_errors", {"top/b": ExpansionNotReadyError("later")}),
        ("consume_errors", {"top/a/1/x": ExpansionNotReadyError("later")}),
        ("consume_errors", {"top/a/1/x": AssetDownloadError("asset")}),
    ],
)
def test_fatal_errors_still_propagate(
    api: _Sync, kind: str, error: dict[str, Exception]
) -> None:
    (expected,) = error.values()
    with pytest.raises(type(expected)) as caught:
        api.crawl(api.adapter(**cast(Any, {kind: error})))
    assert caught.value is expected
    if kind == "expand_errors":
        with pytest.raises(type(expected)) as caught:
            api.plan(api.adapter(expand_errors=cast(Any, error)))
        assert caught.value is expected


@pytest.mark.parametrize("planned", [False, True])
def test_input_data_error_from_sink_is_a_warning(
    api: _Sync, planned: bool, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = api.adapter(
        consume_errors={"top/a/1/x": InputDataError("withdrawn")}
    )
    with caplog.at_level(logging.WARNING, logger="ladon"):
        if planned:
            result = api.execute(api.plan(adapter), adapter)
        else:
            result = api.crawl(adapter)

    assert result.leaves_failed == 1
    assert result.failures[0].reason_category == "input_data"
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert "withdrawn" in caplog.text


def test_input_data_child_list_error_skips_the_branch(api: _Sync) -> None:
    class Both(InputDataError, PartialExpansionError):
        pass

    result = api.crawl(api.adapter(expand_errors={"top/b": Both("x")}))
    (failure,) = result.failures
    assert failure.branch_isolated is True
    assert failure.reason_category == "input_data"


def test_fatal_input_data_error_is_still_logged_as_an_error(
    api: _Sync, caplog: pytest.LogCaptureFixture
) -> None:
    class Both(InputDataError, AssetDownloadError):
        pass

    with pytest.raises(Both):
        api.crawl(api.adapter(consume_errors={"top/a/1/x": Both("x")}))
    assert logging.ERROR in [record.levelno for record in caplog.records]


# ---------------------------------------------------------------------------
# Category and retryability
# ---------------------------------------------------------------------------


def _failure_of(exc: BaseException) -> CrawlFailure:
    return make_failure("consume", exc, ref=None, parent_ref=None)


def _chain(*links: BaseException) -> BaseException:
    for outer, inner in zip(links, links[1:], strict=False):
        outer.__cause__ = inner
    return links[0]


def _with_attribute(value: object) -> Exception:
    exc = Exception("x")
    cast(Any, exc).retryable = value
    return exc


class _Withdrawn(InputDataError):
    retryable = True


class _Raising(Exception):
    @property
    def retryable(self) -> bool:
        raise RuntimeError("broken property")


def _cycle() -> BaseException:
    one, two = Exception("one"), Exception("two")
    one.__cause__, two.__cause__ = two, one
    return one


@pytest.mark.parametrize(
    ("exc", "retryable"),
    [
        (Exception("x"), False),
        (RequestTimeoutError("x"), True),
        (TransientNetworkError("x"), True),
        (RateLimitedError(429, None), True),
        (CircuitOpenError("example.com"), True),
        (RobotsBlockedError("x"), False),
        (InputDataError("x"), False),
        (InputDataError("x", retryable=True), True),
        (_Withdrawn("x"), True),
        (_Withdrawn("x", retryable=False), False),
        (_chain(InputDataError("x"), RequestTimeoutError("x")), True),
        (_chain(KeyError(), ValueError(), RequestTimeoutError("x")), True),
        (
            _chain(
                InputDataError("x", retryable=False), RequestTimeoutError("x")
            ),
            False,
        ),
        (_with_attribute("yes"), False),
        (_with_attribute(1), False),
        (_chain(_with_attribute(len), RequestTimeoutError("x")), True),
        (_cycle(), False),
        (_Raising("x"), False),
        (_chain(_Raising("x"), RequestTimeoutError("x")), True),
    ],
)
def test_retryable(exc: BaseException, retryable: bool) -> None:
    assert _failure_of(exc).retryable is retryable


class _Cancelled(Exception):
    @property
    def retryable(self) -> bool:
        raise asyncio.CancelledError


def test_cancelled_retryable_property_fails_only_its_leaf(api: _Sync) -> None:
    adapter = api.adapter(consume_errors={"top/a/1/x": _Cancelled("x")})
    result = api.crawl(adapter)

    (failure,) = result.failures
    assert failure.exc_type == "_Cancelled"
    assert failure.retryable is False
    assert result.leaves_failed == 1
    assert "top/b/2/y" in adapter.calls


def test_interrupt_from_retryable_property_propagates() -> None:
    class Interrupted(Exception):
        @property
        def retryable(self) -> bool:
            raise KeyboardInterrupt

    adapter = _Adapter(consume_errors={"top/a/1/x": Interrupted("x")})
    with pytest.raises(KeyboardInterrupt):
        _Sync().crawl(adapter)


def test_failure_time_is_taken_before_adapter_code_runs() -> None:
    read_at: list[datetime] = []

    class Timed(Exception):
        @property
        def retryable(self) -> bool:
            read_at.append(datetime.now(UTC))
            time.sleep(0.002)
            return False

    failure = _failure_of(Timed("x"))
    assert failure.ts <= read_at[0]


def test_circuit_open_cause_makes_sink_failure_retryable(api: _Sync) -> None:
    try:
        try:
            raise CircuitOpenError("example.com")
        except CircuitOpenError as exc:
            raise LeafUnavailableError("unavailable") from exc
    except LeafUnavailableError as error:
        adapter = api.adapter(consume_errors={"top/a/1/x": error})

    result = api.crawl(adapter)
    (failure,) = result.failures
    assert failure.retryable is True


def test_retryable_ignores_implicit_context() -> None:
    try:
        try:
            raise RequestTimeoutError("slow")
        except RequestTimeoutError:
            raise LeafUnavailableError("gone")  # noqa: B904
    except LeafUnavailableError as exc:
        assert exc.__context__ is not None
        assert _failure_of(exc).retryable is False


@pytest.mark.parametrize(
    ("exc", "category"),
    [
        (InputDataError("x"), "input_data"),
        (_Withdrawn("x"), "input_data"),
        (
            _chain(LeafUnavailableError("x"), InputDataError("x")),
            "crawler_structural",
        ),
        (KeyError("x"), "crawler_structural"),
    ],
)
def test_reason_category(exc: BaseException, category: str) -> None:
    assert _failure_of(exc).reason_category == category


def test_input_data_error_survives_pickling() -> None:
    error = pickle.loads(pickle.dumps(InputDataError("a", 1, retryable=True)))
    assert error.args == ("a", 1)
    assert error.retryable is True


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def _plan(
    errors: tuple[str, ...] = (), failures: tuple[CrawlFailure, ...] = ()
) -> CrawlPlan[Any]:
    return CrawlPlan(
        record="top",
        leaves=(Ref("one"), Ref("two")),
        errors=errors,
        failures=failures,
    )


def test_plan_with_both_keeps_both(api: _Sync) -> None:
    result = api.execute(_plan(("old text",), (_BRANCH,)), api.adapter())
    assert result.failures == (_BRANCH,)
    assert result.failures[0].ts == _TS
    assert result.errors == ("old text",)


def test_plan_with_only_errors_is_converted(api: _Sync) -> None:
    before = datetime.now(UTC)
    adapter = api.adapter(consume_errors={"one": KeyError("price")})
    result = api.execute(_plan(("first", "second")), adapter)

    ts = result.failures[0].ts
    assert before <= ts <= result.failures[2].ts
    assert result.failures[:2] == tuple(
        CrawlFailure(
            stage="expand",
            ref=None,
            parent_ref=None,
            exc_type="LegacyExpansionError",
            message=text,
            reason_category="crawler_structural",
            retryable=False,
            ts=ts,
            branch_isolated=True,
        )
        for text in ("first", "second")
    )
    assert [failure.ts for failure in result.failures[:2]] == [ts, ts]
    assert result.errors[:2] == ("first", "second")
    assert len(result.errors) == 3


def test_plan_with_only_failures_still_has_errors(api: _Sync) -> None:
    result = api.execute(_plan(failures=(_BRANCH,)), api.adapter())
    assert result.failures == (_BRANCH,)
    assert result.failures[0].ts == _TS
    assert result.errors == ("expander branch 'b': page 2 missing",)


def test_async_on_progress_is_refused_before_the_plan_is_read() -> None:
    class Unprintable:
        def __str__(self) -> str:
            raise RuntimeError("unprintable")

    async def on_progress(done: int, total: int) -> None:
        pass

    plan = _plan(failures=(replace(_BRANCH, ref=Unprintable()),))
    with pytest.raises(TypeError, match="on_progress"):
        _Async().execute(plan, _AsyncAdapter(), on_progress=on_progress)


def test_filters_keep_failures() -> None:
    plan = _plan(("text",), (_BRANCH,))
    filtered = plan.excluding(lambda ref: ref.url == "one").limited_to(1)
    assert filtered.leaves == (Ref("two"),)
    assert filtered.failures == (_BRANCH,)
    assert filtered.failures[0].ts == _TS
    assert filtered.errors == ("text",)


@pytest.mark.parametrize(
    "bad",
    [
        replace(_BRANCH, stage="consume"),
        replace(_BRANCH, stage="discover"),
        replace(_BRANCH, branch_isolated=False),
        replace(_BRANCH, branch_isolated=cast(Any, "false")),
    ],
)
def test_invalid_plan_failure_is_refused_first(
    api: _Sync, bad: CrawlFailure, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = api.adapter()
    with caplog.at_level(logging.DEBUG, logger="ladon"):
        with pytest.raises(ValueError, match="CrawlPlan.failures"):
            api.execute(_plan(failures=(_BRANCH, bad)), adapter)
    assert adapter.calls == []
    assert caplog.records == []
    assert current_run() is None


def test_identity_is_checked_before_failures(api: _Sync) -> None:
    plan = replace(
        _plan(failures=(replace(_BRANCH, stage="consume"),)),
        context=RunContext(),
    )
    with pytest.raises(ValueError, match="CrawlPlan.context"):
        api.execute(plan, api.adapter())


# ---------------------------------------------------------------------------
# The deprecated errors field
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _WithRequiredField(RunResult):
    extra: int


@dataclass(frozen=True)
class _Redeclared(RunResult):
    errors: tuple[str, ...]
    extra: int


_RECORD = RunSnapshot(
    run_id="run",
    run_id_generated=False,
    parent_run_id=None,
    attempt=1,
    labels={},
    plugin_name="plugin",
    adapter_version=None,
    ladon_version="0",
    top_ref=None,
    started_at=_TS,
    discovered=1,
    roots_started=1,
    roots_not_ready=0,
    roots_skipped=0,
    expanded=1,
    selected=1,
    committed=1,
    failed=0,
    callback_failed=0,
    rejected=0,
    quarantined=0,
    deferred=0,
    skipped=0,
    consumed=1,
    branch_failures=1,
    failures=(_BRANCH,),
    observer_errors=0,
    cancel_honoured=False,
    status=RunStatus.PARTIAL,
    accounting_complete=True,
    finished_at=_TS,
)
_COMMON: dict[str, Any] = {"failures": (_BRANCH,), "run_record": _RECORD}
_RESULT = RunResult("top", 1, 1, 0, ("text",), **_COMMON)
_HOLDERS: list[Any] = [
    _RESULT,
    PluginRunResult(
        ("top",), (_RESULT,), 1, 1, 0, ("text",), run_record=_RECORD, roots=()
    ),
    _plan(("text",), (_BRANCH,)),
    _WithRequiredField("top", 1, 1, 0, ("text",), 5, **_COMMON),
    _Redeclared("top", 1, 1, 0, ("text",), 5, **_COMMON),
]

every_holder = pytest.mark.parametrize(
    "holder", _HOLDERS, ids=lambda holder: type(holder).__name__
)


@every_holder
def test_reading_errors_warns_once_at_the_caller(holder: Any) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = cast(Any, inspect.currentframe()).f_lineno + 1
        assert holder.errors == ("text",)
    assert [w.category for w in caught] == [DeprecationWarning]
    assert (caught[0].filename, caught[0].lineno) == (__file__, line)


def _changed(holder: Any) -> Any:
    return replace(holder, errors=("other",))


def _times(holder: Any) -> list[datetime]:
    owners = getattr(holder, "results", (holder,))
    return [failure.ts for owner in owners for failure in owner.failures]


def _round_trips(holder: Any, again: Any) -> bool:
    # CrawlFailure.ts is left out of ==, so it needs its own check.
    assert _times(holder)
    assert _times(again) == _times(holder)
    return again == holder


@every_holder
@pytest.mark.parametrize(
    "use",
    [
        replace,
        asdict,
        astuple,
        repr,
        lambda holder: _round_trips(holder, copy.copy(holder)),
        lambda holder: holder != _changed(holder),
        lambda holder: _round_trips(holder, pickle.loads(pickle.dumps(holder))),
        lambda holder: _round_trips(holder, copy.deepcopy(holder)),
    ],
)
def test_other_uses_do_not_warn(
    holder: Any, use: Callable[[Any], object]
) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert use(holder)


def test_errors_behaves_like_an_ordinary_field() -> None:
    assert replace(_RESULT) == _RESULT
    assert _changed(_RESULT).errors == ("other",)
    assert asdict(_RESULT)["errors"] == ("text",)
    assert "errors=('text',)" in repr(_RESULT)
    with pytest.raises(AttributeError):
        cast(Any, _RESULT).errors = ()
    with pytest.raises(TypeError):
        cast(Any, RunResult)("top", 1, 1, 0)


def test_failures_do_not_break_hashing() -> None:
    result = replace(_RESULT, failures=(replace(_BRANCH, ref=_TOP),))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert hash(result) == hash(copy.deepcopy(result))


def test_no_runner_warns(api: _Sync) -> None:
    adapter, _ = _failing_everywhere(api)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert api.crawl(adapter).failures
        assert api.plugin(adapter).results[0].failures
        plan = api.plan(adapter, context=RunContext())
        assert api.execute(plan.excluding(lambda _: False), adapter).failures
        assert api.execute(_plan(("text",)).limited_to(1), adapter).failures


class CliPlugin(_Adapter):
    def __init__(self, client: object) -> None:
        super().__init__(consume_errors={"top/a/1/x": KeyError("price")})

    def discover(self, client: object) -> Sequence[Ref]:
        raise AssertionError("not used")

    @property
    def expanders(self) -> Any:
        level = _Level(self, ("a/1/x", "a/1/y"))
        return (SimpleNamespace(expand=lambda _, c: level.expand(_TOP, c)),)


def test_cli_does_not_warn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ladon",
            "run",
            "--plugin",
            f"{__name__}:CliPlugin",
            "--ref",
            "https://example.test/top",
        ],
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        with pytest.raises(SystemExit) as caught:
            ladon.cli.main()
    assert caught.value.code == 2
    output = capsys.readouterr().out
    assert "errors            1\n  - ref[0] consume failed: 'price'" in output
