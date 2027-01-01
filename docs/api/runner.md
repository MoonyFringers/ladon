# Runner API

The runner drives the crawl loop: it discovers a plugin's roots, expands refs
through the expander chain, and passes each leaf to the sink.

Use `run_plugin()` or `async_run_plugin()` for a complete plugin run. They
call `Source.discover()` once and return a `PluginRunResult` containing the
individual `RunResult` values and their aggregate counts. Use `run_crawl()` or
`async_run_crawl()` only when the caller deliberately owns root discovery or
needs to process one known root.

All runners use the same `RunConfig`. Its `leaf_limit` is a per-root cap for
whole-plugin runs. If a later root raises a fatal error, earlier
roots may already have invoked `on_leaf`; persistence callbacks must therefore
be idempotent when retrying `run_plugin()` or `async_run_plugin()`.

## Run identity

Every runner call is one run with one identity, whether it covers a single
root or a whole plugin. Pass a `RunContext` to choose the identity; without a
`run_id`, Ladon generates one. The exception is planning without a context,
which has no identity of its own and leaves `current_run()` as it was: the run
starts when the plan is executed. Anything called by the run, such as a source,
expander, sink or callback, can read it with `current_run()`:

```python
from ladon import RunConfig, RunContext, current_run, run_plugin


def on_leaf(record: object, parent: object) -> None:
    run = current_run()
    assert run is not None
    save(record, run_id=run.run_id, attempt=run.attempt)


run_plugin(
    plugin,
    client,
    RunConfig(),
    on_leaf=on_leaf,
    context=RunContext(run_id="nightly-0042", labels={"env": "prod"}),
)
```

Runner log records carry the same ID in their `run_id` attribute.

A plan made with a context, by `plan_crawl_sync()` or `plan_crawl()`, is
executed under the identity it was planned with, even when its ID was
generated. Omit `context=` when executing it: any other context object, even
an equal one, raises `ValueError`. A plan made without a context starts a
fresh run each time it is executed.

A plan made with a context runs once. `excluding()`, `limited_to()`,
`copy.copy()` and `dataclasses.replace()` give plans that share the run, so only
one of them can be executed. A later attempt raises `PlanAlreadyExecutedError`,
a `ValueError`, even if the execution raised; a plan whose `context` was changed
by hand is refused with a plain `ValueError` first. A call that is refused for
another reason does not count. In detail:

- The plugin that executes the plan must have the same `name` and `version` as
  the one that planned it, otherwise `ValueError` is raised. It may be a new
  instance.
- Only `leaves` are taken from the plan that is executed. Changing its
  `failures`, `top_ref`, `expanded` or `record` does not change the run.
  `failures` are still checked: a plan with one that is not an isolated branch
  failure is refused.
- The plan must be executed or closed in the process that planned it; a forked
  process gets `ValueError`. It cannot be pickled, and a deep copy cannot be
  executed. To execute a plan in another process, plan without a context and
  pass `context=` to the execution.

If you decide not to execute such a plan, end its run with `close()`. It takes
the status `cancelled` or `failed` and returns the run record. It is an ordinary
method for plans made by `plan_crawl()` too:

```python
plan = plan_crawl_sync(ref, plugin, client, context=RunContext())
if plan.leaves:
    record = execute_plan_sync(plan, plugin, client, RunConfig()).run_record
else:
    record = plan.close(status="cancelled")
```

Asyncio tasks and `asyncio.to_thread()` carry `current_run()` over. Work
submitted to a thread pool does not do so reliably, so submit it under a copy of
the context: `pool.submit(contextvars.copy_context().run, work)`.

## Leaf provenance

While the sink consumes a leaf and while `on_leaf` or `on_planned_leaf` handles
its record, `current_leaf()` returns a `LeafContext`. It says which run, root
and leaf the code is working on, so a store can keep that next to the data
without a change to any signature. The sink and the callback of one leaf see
the same object:

```python
from ladon import current_leaf


class Store:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, int, int, int], object] = {}

    def save(self, record: object) -> None:
        leaf = current_leaf()
        assert leaf is not None  # called from a sink or a leaf callback
        key = (
            leaf.run.run_id,
            leaf.run.attempt,
            leaf.root_index,
            leaf.leaf_index,
        )
        self.rows[key] = record
```

- `(root_index, leaf_index)` identifies a leaf only within one attempt of one
  run. Match stored data on it together with `run.run_id`, and with
  `run.attempt` when several attempts share a `run_id`. Never match on `ref`,
  because refs may repeat.
- `root_index` is the position of the root in discovery order, and 0 for
  `run_crawl()`, `async_run_crawl()` and plan execution.
- `leaf_index` is the zero-based position among the root's leaves after all
  filters and `leaf_limit`. It is the `N` of `ref[N]` in `errors`.
- `parent_ref` is the ref that produced `ref`. It is `None` for the leaves of
  an executed plan.
- `consume_ms` and `callback_ms` are `None` while the leaf runs.

`current_leaf()` is `None` in discovery, expanders and `on_progress`, and
outside a run. A run started from a sink or callback does not see the outer
leaf. Planning without a context is not a run, so it leaves `current_leaf()`
and `current_run()` as they were.

The value is carried over like `current_run()`. A task that outlives the
callback keeps the old value.

## Run record

Every run that ends has a frozen `RunSnapshot`, called its run record. It says
which run it was, what it counted and how it ended: the run identity, the
plugin's `name` and optional `version` attribute, the Ladon version, UTC start
and finish times, root and leaf counts, `failures` and `status`.

- `RunResult` and `PluginRunResult` have it in `run_record`. The results inside
  a plugin run share the record of the whole run. It is ignored when two results
  are compared.
- An exception that ends a run has it in the attribute `run_record`. This holds
  for every exception, `KeyboardInterrupt` and `asyncio.CancelledError`
  included, unless the exception does not allow new attributes. When runs are
  nested, the outer run's record replaces the inner one's.
- Planning with a context is the first half of a run. If it raises, the run
  ends there and the exception has the record; otherwise execution or
  `CrawlPlan.close()` returns it, with the time planning started as
  `started_at`. Planning without a context is not a run and never has a record.

```python
try:
    record = run_plugin(plugin, client, RunConfig()).run_record
except Exception as exc:
    record = getattr(exc, "run_record", None)
    if record is None:  # for example a plugin without expanders
        raise
if record.status is not RunStatus.DONE:
    alert(record)
```

### Leaf outcomes

A leaf that is left after all filters and `leaf_limit` is *selected*. When
`accounting_complete` is `True`, exactly one outcome holds for every selected
leaf:

| What happens | Outcome | Callback runs | In `failures` | Then |
|---|---|---|---|---|
| `consume()` returns and the callback succeeds, or there is none | `committed` | Yes | No | Continue |
| The callback raises an `Exception` | `callback_failed` | Yes | Yes | Continue |
| `consume()` returns `Quarantined(record, reason)` | `quarantined` | No | No | Continue |
| `consume()` raises `LeafRejected(reason)` | `rejected` | No | No | Continue |
| `consume()` raises `ExpansionNotReadyError` | `deferred` | No | No | Stop this root |
| `consume()` raises `AssetDownloadError`, `PartialExpansionError` or `ChildListUnavailableError` | `failed` | No | Yes | Stop the run |
| `consume()` raises another `Exception` | `failed` | No | Yes | Continue |
| The leaf never reaches the sink | `skipped` | No | No | |

The record has a count for each outcome, and

```text
selected == committed + failed + callback_failed + rejected
            + quarantined + deferred + skipped
```

`consumed` is `committed + callback_failed + quarantined`. `expanded` counts the
leaves found before any filter. It is `None` when a root's expansion did not
finish, or for a plan made by hand that does not set it.

After a `KeyboardInterrupt`, a cancellation or another non-`Exception` error,
`accounting_complete` is `False`: leaves already admitted to the sink may have
no outcome, so the counts are lower bounds. A plan ended with
`close(status="cancelled")` was not interrupted: its accounting is complete.

### Status

The first matching row applies, to the run and to each root in
`PluginRunResult.roots`. A leaf is *attempted* here if it is `committed`,
`quarantined`, `failed` or `callback_failed`.

| `status` | Condition |
|---|---|
| `failed` | A fatal error stopped the run, or its plan was closed as `failed` |
| `cancelled` | The run was interrupted, or its plan was closed as `cancelled` |
| `discovery_failed`, `discovery_empty` | See [Discovery outcomes](#discovery-outcomes) |
| `failed` | Leaves were attempted, all of them failed, and no root was not ready |
| `not_ready` | No started root was ready, and no leaf was committed or quarantined |
| `partial` | A leaf, a callback or a branch failed, or a root was not ready |
| `done` | Everything else |

Rejected leaves have no influence on the status, and a quarantined leaf counts
as a success.

`exit_code_for(status)` maps `done` to 0, `failed` to 1, `partial` to 2,
`discovery_failed` and `discovery_empty` to 3, `cancelled` to 4, and
`not_ready` to 75 (EX_TEMPFAIL). Both CLI run commands use this mapping.
The CLI does not catch Ctrl-C: the interpreter's own exit applies, which is 130
in a shell, not 4.

### What stops a run

**Not ready.** `ExpansionNotReadyError` from an expander or the sink stops its
root. `run_plugin()` and `async_run_plugin()` go on with the next root. The root
that stopped is in `PluginRunResult.roots` and counted in the record, but it is
in neither `top_refs` nor `results`. `run_crawl()`, planning and plan
execution raise the error again. Raised by an `on_leaf` callback it is an
ordinary callback failure, and raised by `discover()` a discovery failure, like
any other `Exception`.

**Fatal errors.** The three errors in the table above raised by the sink, any
other `Exception` from the first expander, and any `Exception` from a later
expander that does not just skip a branch stop the run and propagate. The
remaining leaves are `skipped`, and `roots_skipped` counts the discovered roots
that were not started.

In the async runners, leaves already passed to the sink finish first, while
queued ones are skipped. If several leaves raise, a non-`Exception` such as a
cancellation propagates before any other. Next comes the fatal error that
happened first, then the first `ExpansionNotReadyError`.

## Discovery outcomes

Discovery is the call to `discover()` and the reading of the whole iterable it
returns. An async source may return a lazy synchronous iterable, such as a
generator, but not an async iterable. `discovered` is 0 for a run without
discovery.

| Discovery | `status` | `discovered` | Roots |
|---|---|---|---|
| Refs found | From the table above | Their number | Run |
| `EmptyDiscovery(reason)` | `done` | 0 | None |
| Zero refs without `EmptyDiscovery` | `discovery_empty` | 0 | None |
| Any `Exception` | `discovery_failed` | Refs read before it | None |

A source returns `EmptyDiscovery` when there is intentionally nothing to crawl.
The runner logs its reason. Unexplained zero refs are logged as a warning,
because they usually mean that a listing page changed.

A discovery error does not propagate. The refs read before it are dropped, and
the run record has one failure with `stage="discover"`. The deprecated `errors`
also holds `"discovery failed: <message>"`. This includes
`ExpansionNotReadyError` raised by `discover()`. `KeyboardInterrupt` and other
non-`Exception` errors propagate.

A plugin without expanders raises `ValueError` before `discover()` is called.

## Failures

`RunResult.failures` holds one `CrawlFailure` for each skipped expander branch,
failed leaf and failed `on_leaf` or `on_planned_leaf` callback of a run that
still returned. Skipped branches come first, then leaves in source order, also
in the async runners. An `Exception` from `on_progress` is only logged.

```python
result = run_crawl(ref, plugin, client, RunConfig())
for failure in result.failures:
    if failure.branch_isolated:
        print(f"branch {failure.ref} skipped: {failure.message}")
    elif failure.retryable:
        print(f"try {failure.ref} again in a later run")
```

- `stage` is `"discover"`, `"expand"`, `"consume"` or `"callback"`.
  `"discover"` appears only in a `run_record`, because no root was run.
- `reason_category` is `"input_data"` when the plugin raised `InputDataError`,
  and `"crawler_structural"` for everything else.
- `retryable` says whether a **later run** may succeed. It is the first `bool`
  attribute of that name on the exception or along its `__cause__` chain.
  `RequestTimeoutError`, `TransientNetworkError` and `RateLimitedError` have it
  set to `True`, so `raise ... from result.error` passes it on.
- `parent_ref` is the ref that produced `ref`. It is `None` for the leaves of an
  executed plan, because a plan does not keep it.

A `PluginRunResult` has no `failures` of its own. `run_record.failures` covers
the whole run, in the order in which the failures were caught, and includes the
fatal error that ended it. The `failures` of each entry in `results` cover one
root. A rejected, quarantined or not-ready leaf is not a failure.

`CrawlPlan.failures` holds the branches skipped during planning. Execution
carries them into its result with their original `ts`, and raises `ValueError`
for a plan with any other kind of failure.

`errors`, on `RunResult`, `PluginRunResult` and `CrawlPlan`, has the same
failures as strings. It is still a constructor argument, but reading it emits a
`DeprecationWarning`.

Ladon's runners keep the two in step. A result or plan that you construct by
hand holds whatever you give it. When you execute a hand-made plan that has
both, `failures` is authoritative and the strings are kept as given. A hand-made
plan may also have only one of the two, and execution then derives the other.

`leaves_persisted`, on `RunResult` and `PluginRunResult`, is the old name of
`committed`. Reading it emits a `DeprecationWarning`.

## See also

[Concepts](../guides/concepts.md) explains the `RunResult` counters and the
typed plugin errors that determine runner recovery behaviour.

## run_plugin

::: ladon.runner.run_plugin

## async_run_plugin

::: ladon.async_runner.async_run_plugin

## run_crawl

::: ladon.runner.run_crawl

## async_run_crawl

::: ladon.async_runner.async_run_crawl

## RunConfig

::: ladon.runner.RunConfig

## RunResult

::: ladon.runner.RunResult

## PluginRunResult

::: ladon.runner.PluginRunResult

## RunSnapshot

::: ladon.run.RunSnapshot

## RunStatus

::: ladon.run.RunStatus

## RootOutcome

::: ladon.run.RootOutcome

## RootStatus

::: ladon.run.RootStatus

## RootCounts

::: ladon.run.RootCounts

## LeafOutcome

::: ladon.run.LeafOutcome

## LeafRejected

::: ladon.run.LeafRejected

## Quarantined

::: ladon.run.Quarantined

## EmptyDiscovery

::: ladon.run.EmptyDiscovery

## RunContext

::: ladon.run.RunContext

## RunIdentity

::: ladon.run.RunIdentity

## current_run

::: ladon.run.current_run

## PlanAlreadyExecutedError

::: ladon.run.PlanAlreadyExecutedError

## LeafContext

::: ladon.run.LeafContext

## current_leaf

::: ladon.run.current_leaf

## CrawlPlan

::: ladon.runner.CrawlPlan
    options:
      filters:
        - "!^_"
        - "!^(check_executable|claim_run|check_failures|carried_forward)$"

## CrawlFailure

::: ladon.run.CrawlFailure

## InputDataError

::: ladon.run.InputDataError
