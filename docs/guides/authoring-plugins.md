# Authoring Plugins

Ladon crawl plugins live in **separate repos** — the core library is
intentionally unaware of any site-specific logic.  This keeps the framework
dependency-free and each adapter independently versioned.

!!! tip "Ethical crawling: enable robots.txt enforcement"
    When writing a plugin that targets public third-party websites, configure
    your `HttpClient` with `respect_robots_txt=True`.  This is the IETF
    standard (RFC 9309), the established industry norm, and increasingly a
    legal expectation under EU data-protection law.  See
    [Getting Started → Ethical note](../getting-started.md#ethical-note-robotstxt)
    for the full rationale.

## The plugin protocol

A plugin must implement the `CrawlPlugin` protocol:

```python
from ladon.plugins.protocol import CrawlPlugin, Expander, Sink, Source

class MyPlugin:
    name: str                  # short identifier used in logs
    source: Source             # top-level ref discovery
    expanders: list[Expander]  # ordered chain of URL/ref expanders
    sink: Sink                 # leaf processor
```

Ladon uses structural subtyping (PEP 544 `Protocol`).  No inheritance is
required — your class just needs to provide the attributes above.  Instance
attributes set in `__init__` satisfy the protocol at runtime, so the common
pattern is:

```python
from ladon import SyncHttpClientProtocol

class MyPlugin:
    def __init__(self, client: SyncHttpClientProtocol) -> None:
        self.name = "my_plugin"
        self.source = MySource()
        self.expanders = [MyExpander()]
        self.sink = MySink()
```

!!! note "CLI constructor requirement"
    When invoked via `ladon run` or `ladon run-plugin`, the CLI constructs your plugin
    as `plugin_cls(client=client)`.  Make sure your `__init__` accepts
    `client` as a keyword argument.

### Source

A `Source` returns the top-level refs, as a list or any other iterable. A
generator works too; `run_plugin()` reads it to the end before the first root.

```python
from collections.abc import Iterable

from ladon import EmptyDiscovery, Ref, SyncHttpClientProtocol

class MySource:
    def discover(
        self, client: SyncHttpClientProtocol
    ) -> Iterable[Ref] | EmptyDiscovery:
        sales = fetch_open_sales(client)
        if sales.closed_for_season:
            return EmptyDiscovery("closed for the season")
        return [Ref(url) for url in sales.urls]
```

Return `EmptyDiscovery` only when you know there is nothing to crawl. Zero refs
without it are reported as `discovery_empty`, so that a changed listing page
does not pass for a clean run. Raise when discovery fails: `run_plugin()`
reports `discovery_failed` in the result's `run_record`. See
[Discovery outcomes](../api/runner.md#discovery-outcomes).

### Expander

An `Expander` turns one ref into an `Expansion` — the current node's record
plus the child refs to process next (e.g. catalog record + product URLs):

```python
from ladon import SyncHttpClientProtocol
from ladon.plugins.models import Expansion

class MyExpander:
    def expand(
        self, ref: object, client: SyncHttpClientProtocol
    ) -> Expansion:
        """Fetch ref; return its record and child refs.

        Raises:
            ExpansionNotReadyError: ref is not yet ready to be expanded.
            PartialExpansionError: child list is incomplete.
            ChildListUnavailableError: child list could not be retrieved.
        """
        ...
```

Expansion exception handling depends on where the failure occurs:

| Exception | Meaning |
|---|---|
| `ExpansionNotReadyError` | Data not ready; stop this root — a plugin run continues with the next one, caller retries later |
| `PartialExpansionError` | The answer shows that children are missing; abort from the first Expander, otherwise record and skip only the failing branch |
| `ChildListUnavailableError` | The child list couldn't be fetched or parsed; abort from the first Expander, otherwise record and skip only the failing branch |

#### Return all children or raise

An Expander returns the **full** child list or raises. If it loses one page of a
paginated listing and returns the rest, the result looks complete, only smaller:
the missing children are never retried and never counted. The runner can't see
this, so the Expander must:

- raise `PartialExpansionError` if the answer shows that something is missing;
- raise `ChildListUnavailableError` if the list couldn't be fetched or parsed.

From the first Expander either one ends the run as `failed` and propagates. From
a later one only that branch is skipped and counted in `branch_failures`, and
the run is `partial` unless a stronger status applies.

`ladon.testing` checks this for failed requests. Give it a client that works and
gives the same answers each time, usually a fake, and a ref that has children:

```python
from ladon.testing import assert_atomic_expansion

def test_expansion_is_atomic() -> None:
    assert_atomic_expansion(CatalogExpander(), Ref(CATALOG_URL), FakeClient())
```

For an `AsyncExpander`, await `async_assert_atomic_expansion` with an async
client. The children of an `Expander` must come back in the same order each
time. Those of an `AsyncExpander` may come back in any order.

The helper expands once to get the full list, then once for each distinct
request (method, URL, `params`, `headers`, `data` and `json`). A header that
differs each time, such as a request ID, can't be used. Every call of that
request fails with a `TransientNetworkError`, retries included. Each time the
Expander must raise one of the two errors above, or still return the full list,
as it may when the request was an optional one. `expand()` itself must raise
them, not a lazy `child_refs` while it is read. Any other exception fails the
test, `ExpansionNotReadyError` included.

The Expander gets a client with only the methods of the client protocol. It must
not keep answers between expansions: a cache filled by the first one hides lost
children. Test an Expander that has a cache with a fake of your own.

A page that answers successfully but is cut short is not covered, because only
your Expander knows how many children to expect. Test that yourself, with a fake
that returns fewer items than it declares:

```python
import pytest
from ladon import PartialExpansionError

def test_short_page_raises() -> None:
    client = FakeClient(declared_total=20, items=19)
    with pytest.raises(PartialExpansionError):
        CatalogExpander().expand(Ref(CATALOG_URL), client)
```

### Sink

A `Sink` processes each leaf ref (e.g. downloads a product page):

```python
from ladon import SyncHttpClientProtocol

class MySink:
    def consume(
        self, ref: object, client: SyncHttpClientProtocol
    ) -> object:
        """Fetch and process the leaf; return a record for on_leaf callback."""
        ...
```

`LeafUnavailableError` signals that the leaf is temporarily unavailable;
the runner records the failure and moves on. Unexpected exceptions from a
Sink are recorded the same way so other independent leaves still run; their
text remains visible in `RunResult.failures`. Cancellation propagates. An
explicitly fatal `AssetDownloadError` also propagates; when raised by a Sink, it
is counted in `run_record.failed` and recorded in `run_record.failures` on the
exception.
Expansion exceptions also retain their typed contract when raised by a Sink:
`PartialExpansionError` and `ChildListUnavailableError` stop the run and
propagate, and `ExpansionNotReadyError` stops the current root.

Raise `InputDataError` when the fetch worked but the source's data cannot
become a record, such as a withdrawn page or a missing mandatory field. Its
failure has `reason_category="input_data"`, which separates it from a plugin
that needs fixing, and it is logged as a warning.

When a failed request is the reason, raise from its error. The failure is then
`retryable` if the HTTP error is a `RequestTimeoutError`,
`TransientNetworkError`, `RateLimitedError` or `CircuitOpenError`:

```python
from ladon import InputDataError, LeafUnavailableError

result = client.get(ref.url)
if not result.ok:
    raise LeafUnavailableError("product page failed") from result.error
product = parse_product(result.value)
if product.withdrawn:
    raise InputDataError("product was withdrawn")
```

Pass `retryable=True` or `retryable=False` to `InputDataError` to decide it
yourself. In an Expander `InputDataError` is fatal: to skip only one branch,
raise `PartialExpansionError` or `ChildListUnavailableError`.

#### Reject or quarantine a leaf

Two outcomes are neither a stored record nor a failure:

- **Reject** a leaf you do not want: a duplicate, an item out of scope, a
  listing that is too old. Raise `LeafRejected(reason)`. The run stays `done`
  even if every leaf is rejected.
- **Quarantine** a record you did get but do not trust, such as a price that
  fails a plausibility check. Return `Quarantined(record, reason)` instead of the
  record. It counts as a successful consume, but the callback does not run, so
  the record does not reach your main store.

```python
from ladon import LeafRejected, Quarantined

class CheckedSink:
    def consume(
        self, ref: Ref, client: SyncHttpClientProtocol
    ) -> Product | Quarantined[Product]:
        product = fetch_product(ref, client)
        if product.category not in WANTED:
            raise LeafRejected(f"category {product.category}")
        if product.price <= 0:
            review_queue.add(product)
            return Quarantined(product, "implausible price")
        return product
```

Ladon counts quarantined leaves but does not keep their records: store one
before returning it if somebody has to look at it. When the data cannot become
a record at all, raise `InputDataError`, which is a failure.

A sink that uses neither can keep its plain record type as return type. Code
that calls `consume()` through the `Sink` protocol must check for `Quarantined`
before using the result.

### CrawlPlugin

Combine expanders and sink into a plugin:

```python
from ladon import SyncHttpClientProtocol

class ShopPlugin:
    def __init__(self, client: SyncHttpClientProtocol) -> None:
        self.name = "shop_example"
        self.source = CatalogSource()
        self.expanders = [CategoryExpander(), ProductExpander()]
        self.sink = ProductSink()
```

## Running from code

```python
from ladon.networking.client import HttpClient
from ladon.networking.config import HttpClientConfig
from ladon.runner import RunConfig, run_plugin

config = HttpClientConfig(retries=2, min_request_interval_seconds=1.0)
client = HttpClient(config)
plugin = ShopPlugin(client=client)

result = run_plugin(
    plugin=plugin,
    client=client,
    config=RunConfig(leaf_limit=100),
    on_leaf=lambda leaf_record, parent_record: db.save(leaf_record),
)
print(f"fetched {result.leaves_consumed}, failed {result.leaves_failed}")
client.close()
```

`run_plugin()` calls `plugin.source.discover(client)` once and processes each
returned root in source order. Its `PluginRunResult.results` preserves each
root's `RunResult`; `leaf_limit` applies per root. Use `run_crawl(top_ref, ...)`
when your application deliberately owns discovery or has one known root.
Inside `on_leaf`, `current_leaf()` says which run, root and leaf the record
belongs to; see [Leaf provenance](../api/runner.md#leaf-provenance).
Check `result.run_record.status` to see how the run ended: a discovery error is
returned, not raised, and so is a root that is not ready. A fatal error is
raised, with the same record in its `run_record` attribute.
If a later root raises a fatal error, earlier roots may already have
called `on_leaf`; make persistence callbacks idempotent before retrying a
whole-plugin run.

## Running from the CLI

```bash
ladon run --plugin mypackage.adapters:ShopPlugin \
          --ref https://example-shop.com/categories/electronics
ladon run-plugin --plugin mypackage.adapters:ShopPlugin
```

`run-plugin` discovers and runs all roots. Both commands accept
`--respect-robots-txt`. The CLI uses default `RunConfig` settings (no leaf
limit, no `on_leaf` callback). For production use write a Python script that
usually calls `run_plugin()`; use `run_crawl()` when you need explicit per-root
dispatch.

## Async plugins

For high-concurrency crawls implement `AsyncCrawlPlugin` and call
`async_run_plugin()` instead. The async protocols mirror the sync ones with
`async def` methods and `AsyncHttpClientProtocol` as the client parameter.

```python
from ladon import AsyncHttpClientProtocol
from ladon.plugins.async_protocol import AsyncCrawlPlugin, AsyncExpander, AsyncSink, AsyncSource

class AsyncShopPlugin:
    def __init__(self) -> None:
        self.name = "async_shop_example"
        self.source = AsyncCatalogSource()
        self.expanders = [AsyncCategoryExpander(), AsyncProductExpander()]
        self.sink = AsyncProductSink()


class AsyncProductSink:
    async def consume(
        self, ref: object, client: AsyncHttpClientProtocol
    ) -> object:
        result = await client.get(str(ref))
        if not result.ok:
            from ladon.plugins.errors import LeafUnavailableError
            raise LeafUnavailableError(
                f"fetch failed: {result.error}"
            ) from result.error
        return parse_product(result.value)
```

Run it:

```python
import asyncio
from ladon import AsyncHttpClient, async_run_plugin
from ladon.networking.config import HttpClientConfig
from ladon.runner import RunConfig

async def main() -> None:
    config = HttpClientConfig(retries=2, min_request_interval_seconds=0.5)
    async with AsyncHttpClient(config) as client:
        result = await async_run_plugin(
            plugin=AsyncShopPlugin(),
            client=client,
            config=RunConfig(leaf_limit=100, async_concurrency=20),
            on_leaf=my_async_persist,
        )
        print(f"fetched {result.leaves_consumed}, failed {result.leaves_failed}")

asyncio.run(main())
```

`async_run_plugin` accepts the same `RunConfig` as `run_plugin`. The
`async_concurrency` field controls how many leaf fetches run simultaneously
(within each discovered root; default 10). The sync runner ignores it.

## Error taxonomy

Errors are in `ladon.plugins.errors` and `ladon.networking.errors`, except
`InputDataError` and `LeafRejected`, which are in `ladon.run`. All can be imported from `ladon`.

| Error | Layer | Meaning |
|---|---|---|
| `ExpansionNotReadyError` | Plugin | Root not ready yet; stop it and retry later |
| `PartialExpansionError` | Plugin | The answer shows that children are missing |
| `ChildListUnavailableError` | Plugin | The child list couldn't be fetched or parsed |
| `LeafUnavailableError` | Plugin | Individual leaf unavailable |
| `InputDataError` | Plugin | The source's data cannot become a record |
| `LeafRejected` | Plugin | The leaf is not wanted; not a failure |
| `CircuitOpenError` | Networking | Host circuit breaker is open |
| `RobotsBlockedError` | Networking | robots.txt disallows the URL |
| `RequestTimeoutError` | Networking | Request exceeded timeout |
| `TransientNetworkError` | Networking | Connection-level transport failure; all internal retries exhausted |
