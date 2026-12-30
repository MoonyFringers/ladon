# Networking API

The networking layer provides `HttpClient` (sync) and `AsyncHttpClient`
(async) — both backed by the same `HttpClientConfig` and sharing the same
politeness, retry, and resilience policies.

## HttpClientConfig

::: ladon.networking.config.HttpClientConfig

## HttpClient

::: ladon.networking.client.HttpClient

## AsyncHttpClient

`AsyncHttpClient` is the async counterpart to `HttpClient`.  It uses
`httpx` as its backend and implements the same retry, backoff, circuit
breaker, proxy rotation, and auth policies.  Use it with
`async_run_crawl()` and `AsyncCrawlPlugin`.

!!! note "`respect_robots_txt` is not yet supported"
    Passing `respect_robots_txt=True` to `HttpClientConfig` raises
    `NotImplementedError` at `AsyncHttpClient` construction time.
    The default (`False`) is safe for all current use cases.

::: ladon.networking.async_client.AsyncHttpClient

## Retrying POST requests

A POST request is not retried by default, because sending it twice could create
two orders or two comments. Many sites also use POST only to read, for example
a search form or a GraphQL query. For such a request it is safe to ask for
retries, on one call or for the whole client:

```python
config = HttpClientConfig(retries=2)
client = HttpClient(config)
result = client.post(url, json={"query": query}, idempotent=True)

# Or make it the default, and switch it off where a POST changes something.
client = HttpClient(HttpClientConfig(retries=2, idempotent_post=True))
client.post(order_url, json=order, idempotent=False)
```

An idempotent POST follows the same rules as a GET: attempts, backoff,
`Retry-After`, politeness delay, proxy rotation and circuit breaker. So a
status in `retry_on_status` ends as `Err(RateLimitedError(...))` when the
attempts are used up, also with `retries=0`, while a normal POST returns `Ok`
with that status.

`retry_on_status` is `{429, 503}` by default. To retry a 502 too, add it, for
example `retry_on_status=frozenset({429, 502, 503})`. This applies to GET
requests as well.

A file or an iterator, such as a generator, can be read only once, so a second
attempt would send an empty body. `post()` raises `ValueError` before sending
anything when the request is idempotent and `data` is one of these, even with
`retries=0`. Pass bytes, a string or a mapping, or use `idempotent=False`.
Values inside a mapping or a list of pairs are not checked, so they must not be
iterators either.

`idempotent` controls Ladon's own retries only. The HTTP library can still send
a POST again by itself, when it follows a 307 or 308 redirect
(`allow_redirects=False` prevents that) or when it answers a login challenge
such as Digest auth.

## Result type

::: ladon.networking.types

## Error types

::: ladon.networking.errors
