# Runner API

The runner drives the crawl loop: it discovers a plugin's roots, expands refs
through the expander chain, and passes each leaf to the sink.

Use `run_plugin()` or `async_run_plugin()` for a complete plugin run. They
call `Source.discover()` once and return a `PluginRunResult` containing the
individual `RunResult` values and their aggregate counts. Use `run_crawl()` or
`async_run_crawl()` only when the caller deliberately owns root discovery or
needs to process one known root.

All runners use the same `RunConfig`. Its `leaf_limit` is a per-root cap for
whole-plugin runs. If a later root raises a globally fatal error, earlier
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
an equal one, raises `ValueError`. Execute such a plan once: a second
execution would reuse the same run ID. A plan made without a context starts a
fresh run each time it is executed.

Asyncio tasks and `asyncio.to_thread()` carry `current_run()` over. Work
submitted to a thread pool does not do so reliably, so submit it under a copy of
the context: `pool.submit(contextvars.copy_context().run, work)`.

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

- `stage` is `"expand"`, `"consume"` or `"callback"`. `"discover"` is reserved:
  no runner reports it yet, and a discovery error propagates.
- `reason_category` is `"input_data"` when the plugin raised `InputDataError`,
  and `"crawler_structural"` for everything else.
- `retryable` says whether a **later run** may succeed. It is the first `bool`
  attribute of that name on the exception or along its `__cause__` chain.
  `RequestTimeoutError`, `TransientNetworkError` and `RateLimitedError` have it
  set to `True`, so `raise ... from result.error` passes it on.
- `parent_ref` is the ref that produced `ref`. It is `None` for the leaves of an
  executed plan, because a plan does not keep it.

A fatal error propagates to the caller and is not in `failures`. A
`PluginRunResult` has no `failures` of its own; read those of each entry in
`results`.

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

## RunContext

::: ladon.run.RunContext

## RunIdentity

::: ladon.run.RunIdentity

## current_run

::: ladon.run.current_run

## CrawlPlan

::: ladon.runner.CrawlPlan

## CrawlFailure

::: ladon.run.CrawlFailure

## InputDataError

::: ladon.run.InputDataError
