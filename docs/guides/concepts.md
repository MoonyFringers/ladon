# Concepts

[How Ladon Works](how-ladon-works.md) introduces the Source → Expander → Sink
pipeline. This guide explains the value types and error signals that make that
pipeline predictable when you write a plugin. For method signatures and every
field, see the [API reference](../api/runner.md).

## `Ref`: an immutable pointer with context

A `Ref` is the small value passed from a Source or Expander to the next stage
of a crawl. It has a canonical `url` and an optional `raw` mapping for
site-specific data discovered alongside that URL:

```python
@dataclass(frozen=True)
class Ref:
    url: str
    raw: Mapping[str, object]
```

`Ref` is frozen so a stage cannot accidentally change a reference that the
runner is still using. Treat it as a value: when an Expander needs to add
context, it constructs a new child ref rather than mutating an existing one.

`raw` deliberately has no shared schema. An Expander can put pre-fetched
listing data, an ID, or parent metadata there for the Sink to use. This keeps
the context on the child ref instead of making the runner thread parent state
through its traversal. The runner can therefore remain generic, while a Sink
receives exactly the context its plugin needs and can avoid an unnecessary
request.

For a complete example, see [Carry listing context in `ref.raw`](cookbook.md#carry-listing-context-in-refraw).

## `RunResult`: deciding whether a crawl succeeded

`run_crawl()` and the plan execution entry points return a frozen `RunResult`.
Its counters describe separate parts of the pipeline:

| Field | Meaning |
|---|---|
| `leaves_consumed` | Leaves whose `Sink.consume()` returned, even if the record was quarantined or `on_leaf` later failed. |
| `committed` | Leaves for which both `Sink.consume()` and `on_leaf` completed. Without an `on_leaf` callback, a returned record is enough. |
| `leaves_failed` | Leaves whose `Sink.consume()` failed, whether with a classified `LeafUnavailableError` or an unexpected exception. Callback failures are not included. |

These three are a summary. `result.run_record` has the complete accounting:
after `RunConfig.leaf_limit` is applied, every selected leaf ends in exactly one
of seven outcomes.

```text
selected == committed + failed + callback_failed + rejected
            + quarantined + deferred + skipped
```

So `leaves_consumed + leaves_failed` can be smaller than the number of leaves:
rejected, deferred and skipped leaves are in neither. The
[runner reference](../api/runner.md#leaf-outcomes) says what leads to each
outcome. An interrupted run is the one exception to the rule, and has
`accounting_complete=False`.

`leaves_persisted` is the deprecated name of `committed`.

To see whether a crawl succeeded, read `result.run_record.status`: it is `done`
only if no leaf, callback or branch failed and every root was ready.
`leaves_failed == 0` alone is not sufficient: it says no Sink failed, but an
earlier Expander branch may have been skipped or a callback may have failed. If
the call raises instead, the exception has the same record in its `run_record`
attribute.

`failures` is the complete per-run diagnostic list, with one `CrawlFailure` per
problem. A skipped branch of a later Expander has `stage="expand"` and
`branch_isolated=True`; a failed leaf has `stage="consume"`, and a failing
`on_leaf` callback `stage="callback"`. Each also names the `ref`, the exception,
and whether a later run may succeed (`retryable`). This lets a caller
distinguish a partial traversal from an individual leaf or persistence failure
without parsing logs or messages.

To follow a run while it happens, give it an observer:
`RunContext(observer=...)`. It is told when each root and leaf ends, and gets
the final record last. An interruption can leave out some leaves. See
[Run events](../api/runner.md#run-events).

The older `errors` field has the same failures as strings. Reading it is
deprecated.

## Discovery outcomes: nothing to do, or something wrong

Zero refs can mean that there is nothing to crawl today, or that the source
stopped finding what is there. Only the source can tell, so it says the former
by returning `EmptyDiscovery(reason)`. A whole-plugin run records the
difference in `PluginRunResult.run_record.status`: `done` for an intentional
empty result, `discovery_empty` for an unexplained one, and `discovery_failed`
when `discover()` or its iterable raised. A failed discovery runs no root, even
if some refs were already read, so a truncated listing is not mistaken for a
complete one.

## Plugin errors: typed recovery signals

Expansion exceptions retain typed recovery meanings because a failed branch
can affect the shape or completeness of the whole crawl. Phase 3 has a
different boundary: a crawl may process thousands of independent leaves, so
one leaf's unexpected exception should not discard records already fetched or
prevent the remaining leaves from being attempted. The runner therefore
records ordinary `Exception` values raised by `Sink.consume()` in
`RunResult.failures`, increments `leaves_failed`, and continues. The exception's
text is preserved in `CrawlFailure.message` rather than being silently dropped.

| Exception | Raise it when | Runner behaviour |
|---|---|---|
| `ExpansionNotReadyError` | The resource is not ready to expand, such as content that is not live. | From any Expander or a Sink, stops the current root. A whole-plugin run continues with the next root; a single-root call re-raises it. Retry on a later schedule, not within the same run. |
| `PartialExpansionError` | A valid response says the child list is incomplete. | From the first Expander, re-raises. From a later Expander, records the branch error and continues with siblings. |
| `ChildListUnavailableError` | The child list cannot be retrieved or parsed into a usable list. | From the first Expander, re-raises. From a later Expander, records the branch error and continues with siblings. |
| `LeafUnavailableError` | One leaf cannot be fetched or parsed. | Records a leaf error, increments `leaves_failed`, and continues with the next leaf, as for other non-fatal `Exception` values from `Sink.consume()`. |
| `InputDataError` | A leaf was fetched, but the source's data cannot become a record, such as a withdrawn page. | From a Sink, as for `LeafUnavailableError`, with `reason_category="input_data"`. From any Expander, re-raises. |
| `LeafRejected` | A leaf is not wanted, such as a duplicate or an item out of scope. | From a Sink, counts the leaf as `rejected`, logs the reason and continues. It is not a failure. |

The first Expander produces the crawl root, so it has no sibling branch for
the runner to isolate. At deeper levels, isolating a failed branch preserves
the rest of the tree. `PartialExpansionError` and
`ChildListUnavailableError` are separate because the former says the payload
was valid but incomplete, while the latter says there is no usable child list.

`AssetDownloadError` is deliberately outside this recovery taxonomy. The
runner does not recover from it: it propagates and aborts the run, and leaves
that have not started are skipped. If an asset
failure should be non-fatal for a plugin, catch it inside that plugin before
returning from its Expander or Sink.

Cancellation and other non-`Exception` `BaseException` subclasses also
propagate unchanged. In particular, an async leaf cancellation is never
reported as a completed crawl with that leaf counted as failed.

To stop a run without interrupting a leaf, pass a `CancellationToken` in the
`RunContext`: leaves that have started finish, and no further work starts. The
run then returns normally, usually with status `cancelled`, so
[check the status](../api/runner.md#cancellation).

For the scheduling-boundary pattern, see [Resume a not-ready or partial crawl](cookbook.md#resume-a-not-ready-or-partial-crawl).

## `Result`, `Ok`, and `Err`: HTTP outcomes without exceptions

At the HTTP boundary, `HttpClient` returns a frozen `Result` rather than
raising a transport failure into plugin code. A `Result` contains either a
`value` or an `error`, plus request metadata; use `.ok` to select the path.
`Ok(value, meta)` and `Err(error, meta)` are the corresponding constructors.

```python
result = client.get(url)
if result.ok:
    response = result.value
else:
    error = result.error
```

This makes expected network outcomes explicit and preserves request context
such as status and retry information alongside either outcome. For most HTTP
statuses, status is transport metadata: the client returns `Ok`, so a plugin
chooses what a non-2xx response means for its site. The exception is a
response to a `GET` or `HEAD` request, or to a
[POST marked as idempotent](../api/networking.md#retrying-post-requests),
whose status is configured in `retry_on_status`
(by default, 429 and 503): the client retries it and returns
`Err(RateLimitedError(...))` when those retries are exhausted, because it
already recognizes that response as a rate-limit signal.

This does not conflict with the plugin exceptions above. `Result` is the
low-level HTTP contract: it reports what happened to a request without making
a crawl-policy decision. The typed plugin exceptions are the higher-level
signals an Expander or Sink raises after interpreting that result, and tell the
runner how the crawl should recover. Keep that boundary clear: inspect the
HTTP `Result` in plugin code, then raise one of the documented plugin errors
only when its specific crawl meaning applies.
