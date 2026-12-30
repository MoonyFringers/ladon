# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownParameterType=false
"""Contract tests for discovery outcomes and the run record (ADR-017)."""

from __future__ import annotations

import asyncio
import copy
import logging
import pickle
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError
from typing import Any, cast

import pytest

import ladon
from ladon import (
    EmptyDiscovery,
    Expansion,
    InputDataError,
    PartialExpansionError,
    PluginRunResult,
    Ref,
    RunConfig,
    RunContext,
    RunIdentity,
    RunSnapshot,
    RunStatus,
    TransientNetworkError,
    async_run_plugin,
    current_run,
    run_plugin,
)

_CLIENT = cast(Any, None)
_CONFIG = RunConfig()
_ONE = (Ref("one"),)
_TWO = (Ref("one"), Ref("two"))


def _no_errors() -> dict[str, BaseException]:
    return {}


def _no_calls() -> list[str]:
    return []


@dataclass
class _Adapter:
    """Two expanders: root -> a, b -> a/1, b/1."""

    found: Any = _ONE
    expand_errors: dict[str, BaseException] = field(default_factory=_no_errors)
    consume_errors: dict[str, BaseException] = field(default_factory=_no_errors)
    callback_errors: dict[str, BaseException] = field(
        default_factory=_no_errors
    )
    leaves: bool = True
    calls: list[str] = field(default_factory=_no_calls)
    seen: RunIdentity | None = None
    name: str = "discovery"

    @property
    def source(self) -> Any:
        return self

    @property
    def expanders(self) -> Any:
        return (_Level(self, ("a", "b")), _Level(self, ("1",)))

    @property
    def sink(self) -> Any:
        return self

    def discover(self, client: object) -> Any:
        self.calls.append("discover")
        self.seen = current_run()
        if isinstance(self.found, BaseException):
            raise self.found
        return self.found

    def consume(self, ref: Ref, client: object) -> str:
        if (error := self.consume_errors.get(ref.url)) is not None:
            raise error
        return ref.url

    def callback(self, record: str, other: object) -> None:
        self.calls.append(f"callback {record}")
        if (error := self.callback_errors.get(record)) is not None:
            raise error


@dataclass(frozen=True)
class _Level:
    owner: _Adapter
    names: tuple[str, ...]

    def expand(self, ref: Ref, client: object) -> Expansion:
        self.owner.calls.append(f"expand {ref.url}")
        if (error := self.owner.expand_errors.get(ref.url)) is not None:
            raise error
        names = self.names if self.owner.leaves else ()
        return Expansion(
            record=ref.url,
            child_refs=tuple(Ref(f"{ref.url}/{name}") for name in names),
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

    async def discover(self, client: object) -> Any:  # type: ignore[override]
        return super().discover(client)

    async def consume(self, ref: Ref, client: object) -> str:  # type: ignore[override]
        await asyncio.sleep(0)
        return super().consume(ref, client)

    async def callback(self, record: str, other: object) -> None:  # type: ignore[override]
        super().callback(record, other)


class _Sync:
    adapter: type[_Adapter] = _Adapter

    def run(self, a: Any, **kwargs: Any) -> PluginRunResult:
        return run_plugin(a, _CLIENT, _CONFIG, a.callback, **kwargs)


class _Async(_Sync):
    adapter = _AsyncAdapter

    def run(self, a: Any, **kwargs: Any) -> PluginRunResult:
        return asyncio.run(
            async_run_plugin(a, _CLIENT, _CONFIG, a.callback, **kwargs)
        )


@pytest.fixture(params=[_Sync, _Async], ids=["sync", "async"])
def api(request: pytest.FixtureRequest) -> _Sync:
    return request.param()


def _assert_no_roots(result: PluginRunResult) -> None:
    assert result.top_refs == ()
    assert result.results == ()
    assert result.leaves_consumed == 0
    assert result.committed == 0
    assert result.leaves_failed == 0
    assert result.run_record.roots_started == 0


def _records(
    caplog: pytest.LogCaptureFixture, text: str
) -> list[logging.LogRecord]:
    return [r for r in caplog.records if text in r.getMessage()]


def test_new_names_are_exported() -> None:
    for name in ("EmptyDiscovery", "RunSnapshot", "RunStatus"):
        assert name in ladon.__all__
        assert name in ladon.run.__all__
    assert [status.value for status in RunStatus] == [
        "done",
        "failed",
        "partial",
        "discovery_failed",
        "discovery_empty",
        "cancelled",
        "not_ready",
    ]


@pytest.mark.parametrize(
    "make", [tuple, list, iter], ids=["tuple", "list", "iterator"]
)
def test_refs_found(api: _Sync, make: Any) -> None:
    adapter = api.adapter(found=make(_TWO))
    result = api.run(adapter, context=RunContext(run_id="r"))
    record = result.run_record

    assert result.top_refs == _TWO
    assert len(result.results) == 2
    assert result.errors == ()
    assert record == RunSnapshot(
        run_id="r",
        run_id_generated=False,
        parent_run_id=None,
        attempt=1,
        labels={},
        plugin_name="discovery",
        adapter_version=None,
        ladon_version=ladon.__version__,
        top_ref=None,
        started_at=record.started_at,
        discovered=2,
        roots_started=2,
        roots_not_ready=0,
        roots_skipped=0,
        expanded=4,
        selected=4,
        committed=4,
        failed=0,
        callback_failed=0,
        rejected=0,
        quarantined=0,
        deferred=0,
        skipped=0,
        consumed=4,
        branch_failures=0,
        failures=(),
        observer_errors=0,
        cancel_honoured=False,
        status=RunStatus.DONE,
        accounting_complete=True,
        finished_at=record.finished_at,
    )
    assert record.started_at.utcoffset() == timedelta(0)
    assert record.finished_at.utcoffset() == timedelta(0)
    assert record.started_at <= record.finished_at


def test_intentional_empty(
    api: _Sync, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = api.adapter(found=EmptyDiscovery("closed today"))
    with caplog.at_level(logging.INFO, logger="ladon"):
        result = api.run(adapter)

    _assert_no_roots(result)
    assert result.errors == ()
    assert result.run_record.status is RunStatus.DONE
    assert result.run_record.discovered == 0
    assert result.run_record.failures == ()
    (log,) = _records(caplog, "closed today")
    assert log.levelno == logging.INFO
    assert vars(log)["reason"] == "closed today"
    assert vars(log)["plugin"] == "discovery"


@pytest.mark.parametrize(
    "make", [tuple, list, lambda: iter(())], ids=["tuple", "list", "iterator"]
)
def test_unexplained_empty(
    api: _Sync, make: Any, caplog: pytest.LogCaptureFixture
) -> None:
    result = api.run(api.adapter(found=make()))

    _assert_no_roots(result)
    assert result.errors == ()
    assert result.run_record.status is RunStatus.DISCOVERY_EMPTY
    assert result.run_record.discovered == 0
    assert result.run_record.failures == ()
    (log,) = _records(caplog, "no EmptyDiscovery")
    assert log.levelno == logging.WARNING


@pytest.mark.parametrize(
    "found, text",
    [
        (EmptyDiscovery("closed today"), "intentionally empty"),
        ((), "no EmptyDiscovery"),
    ],
    ids=["intentional", "unexplained"],
)
def test_logging_error_is_not_a_discovery_failure(
    api: _Sync, found: Any, text: str, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(record: logging.LogRecord) -> bool:
        if text in record.getMessage():
            raise RuntimeError("logging setup")
        return True

    logger = logging.getLogger("ladon.runner")
    logger.addFilter(broken)
    try:
        with caplog.at_level(logging.INFO, logger="ladon"):
            with pytest.raises(RuntimeError, match="logging setup"):
                api.run(api.adapter(found=found))
    finally:
        logger.removeFilter(broken)


def _assert_discovery_failed(
    result: PluginRunResult,
    discovered: int,
    exc_type: str,
    message: str,
) -> None:
    _assert_no_roots(result)
    record = result.run_record
    assert record.status is RunStatus.DISCOVERY_FAILED
    assert record.discovered == discovered
    (failure,) = record.failures
    assert failure.stage == "discover"
    assert (failure.ref, failure.parent_ref) == (None, None)
    assert failure.branch_isolated is False
    assert (failure.exc_type, failure.message) == (exc_type, message)
    with pytest.warns(DeprecationWarning):
        assert result.errors == (f"discovery failed: {message}",)


@pytest.mark.parametrize(
    "error, category, retryable",
    [
        (RuntimeError("boom"), "crawler_structural", False),
        (InputDataError("boom"), "input_data", False),
        (TransientNetworkError("boom"), "crawler_structural", True),
        (ladon.ExpansionNotReadyError("boom"), "crawler_structural", False),
    ],
)
def test_discover_raises(
    api: _Sync,
    error: Exception,
    category: str,
    retryable: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = api.adapter(found=error)
    result = api.run(adapter)

    _assert_discovery_failed(result, 0, type(error).__name__, "boom")
    (failure,) = result.run_record.failures
    assert failure.reason_category == category
    assert failure.retryable is retryable
    (log,) = _records(caplog, "discovery failed")
    assert log.levelno == logging.ERROR
    assert vars(log)["error_type"] == type(error).__name__
    assert current_run() is None


def test_generator_raises_after_two_refs(api: _Sync) -> None:
    def refs() -> Iterator[Ref]:
        yield from _TWO
        raise RuntimeError("page 2 missing")

    adapter = api.adapter(found=refs())
    result = api.run(adapter)

    _assert_discovery_failed(result, 2, "RuntimeError", "page 2 missing")
    # Neither an expansion nor a callback.
    assert adapter.calls == ["discover"]


def test_none_is_a_discovery_failure(api: _Sync) -> None:
    result = api.run(api.adapter(found=None))

    _assert_discovery_failed(
        result, 0, "TypeError", "'NoneType' object is not iterable"
    )


def test_interrupt_propagates(api: _Sync) -> None:
    adapter = api.adapter(found=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        api.run(adapter)
    assert current_run() is None


def test_no_expanders_is_refused_before_discovery(api: _Sync) -> None:
    calls: list[str] = []
    bound: list[RunIdentity | None] = []

    class _Flat(api.adapter):
        @property
        def expanders(self) -> Any:
            bound.append(current_run())
            return ()

    with pytest.raises(ValueError, match="no expanders configured"):
        api.run(_Flat(calls=calls))
    assert calls == []
    assert bound == [None]


_LEAVES = ("one/a/1", "one/b/1")


def _failing(*urls: str) -> dict[str, BaseException]:
    return {url: RuntimeError(url) for url in urls}


@pytest.mark.parametrize(
    "setup, status, failures",
    [
        ({}, RunStatus.DONE, 0),
        (
            {"consume_errors": _failing(_LEAVES[0])},
            RunStatus.PARTIAL,
            1,
        ),
        (
            {"callback_errors": _failing(_LEAVES[0])},
            RunStatus.PARTIAL,
            1,
        ),
        (
            {"expand_errors": {"one/a": PartialExpansionError("cut")}},
            RunStatus.PARTIAL,
            1,
        ),
        ({"consume_errors": _failing(*_LEAVES)}, RunStatus.FAILED, 2),
        ({"callback_errors": _failing(*_LEAVES)}, RunStatus.FAILED, 2),
        (
            {
                "consume_errors": _failing(_LEAVES[0]),
                "callback_errors": _failing(_LEAVES[1]),
            },
            RunStatus.FAILED,
            2,
        ),
        ({"leaves": False}, RunStatus.DONE, 0),
    ],
    ids=[
        "done",
        "leaf",
        "callback",
        "branch",
        "all-leaves",
        "all-callbacks",
        "mixed",
        "no-leaves",
    ],
)
def test_status(
    api: _Sync, setup: dict[str, Any], status: RunStatus, failures: int
) -> None:
    result = api.run(api.adapter(**setup))

    assert result.run_record.status is status
    assert len(result.run_record.failures) == failures
    assert result.run_record.failures == result.results[0].failures


def test_status_and_failures_cover_all_roots(api: _Sync) -> None:
    adapter = api.adapter(
        found=_TWO, consume_errors=_failing("two/b/1", "one/a/1", "one/b/1")
    )
    result = api.run(adapter)

    assert result.run_record.status is RunStatus.PARTIAL
    assert [f.message for f in result.run_record.failures] == [
        "one/a/1",
        "one/b/1",
        "two/b/1",
    ]


@pytest.mark.parametrize(
    "context",
    [
        None,
        RunContext(
            run_id="r", parent_run_id="p", attempt=3, labels={"env": "test"}
        ),
    ],
    ids=["generated", "supplied"],
)
@pytest.mark.parametrize("found", [_ONE, RuntimeError("boom")])
def test_record_identity_is_current_run(
    api: _Sync, context: RunContext | None, found: Any
) -> None:
    adapter = api.adapter(found=found)
    record = api.run(adapter, context=context).run_record

    assert adapter.seen is not None
    assert (
        RunIdentity(
            run_id=record.run_id,
            parent_run_id=record.parent_run_id,
            attempt=record.attempt,
            labels=record.labels,
            run_id_generated=record.run_id_generated,
        )
        == adapter.seen
    )
    assert record.run_id_generated is (context is None)


def test_adapter_version(api: _Sync) -> None:
    class _Versioned(api.adapter):
        version = "2.1"

    assert api.run(_Versioned()).run_record.adapter_version == "2.1"
    assert api.run(api.adapter()).run_record.adapter_version is None


def test_version_that_is_not_a_string(api: _Sync) -> None:
    class _Numbered(api.adapter):
        version = 2

    assert api.run(_Numbered()).run_record.adapter_version == "2"


def test_version_that_cannot_be_read(api: _Sync) -> None:
    class _Unreadable(api.adapter):
        @property
        def version(self) -> str:
            raise PackageNotFoundError("ladon-unknown")

    result = api.run(_Unreadable())

    assert result.run_record.adapter_version is None
    assert len(result.results) == 1


def test_started_before_version_is_read(api: _Sync) -> None:
    read_at: list[datetime] = []
    name_read_at: list[datetime] = []

    class _Slow(api.adapter):
        def __getattribute__(self, attribute: str) -> Any:
            # ``name`` is a dataclass field, so a property cannot replace it.
            if attribute == "name":
                time.sleep(0.01)
                name_read_at.append(datetime.now(UTC))
            return super().__getattribute__(attribute)

        @property
        def version(self) -> str:
            time.sleep(0.01)
            read_at.append(datetime.now(UTC))
            return "1"

    record = api.run(_Slow()).run_record

    assert record.started_at <= read_at[0]
    # The expander check reads the name before the run starts; the next read
    # is the run's own.
    assert name_read_at[0] < record.started_at <= name_read_at[1]


def test_record_can_be_copied(api: _Sync) -> None:
    adapter = api.adapter(consume_errors=_failing(_LEAVES[0]))
    context = RunContext(labels={"env": "test"})
    record = api.run(adapter, context=context).run_record

    assert asdict(record)["labels"] == {"env": "test"}
    assert pickle.loads(pickle.dumps(record)) == record
    assert copy.deepcopy(record) == record
    assert hash(copy.deepcopy(record)) == hash(record)
    with pytest.raises(TypeError):
        cast(Any, record.labels)["env"] = "prod"


def test_record_does_not_affect_equality(api: _Sync) -> None:
    first = api.run(api.adapter())
    second = api.run(api.adapter())

    assert first.run_record.run_id != second.run_record.run_id
    assert first == second
