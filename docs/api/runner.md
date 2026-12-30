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
