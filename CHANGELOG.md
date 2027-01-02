# Changelog

All notable changes to `ladon-crawl` are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Added

### Fixed

### Changed

---

## [0.4.0] — 2027-01-02

### Added

- **`ladon.testing`** (#200) — `assert_atomic_expansion()` and
  `async_assert_atomic_expansion()` fail each distinct request of an expander
  in turn, and check that it raises `PartialExpansionError` or
  `ChildListUnavailableError`, or still returns every child. The rule, return
  all children or raise, is now in the plugin authoring guide.
- **Cooperative cancellation** (ADR-017, #197) — `RunContext(cancel=...)` takes a
  `CancellationToken`. After `cancel()`, leaves that have started finish and no
  further work starts. A run stopped this way returns normally with status
  `cancelled`, exact counts and `RunSnapshot.cancel_honoured`, so check
  `run_record.status`. An error still propagates. If
  planning is stopped, `CrawlPlan.run_record` is set and the plan cannot be
  executed.
- **Run events** (ADR-017, #196) — `RunContext(observer=...)` gets a typed event
  for everything that happens in a run, from `run_started` to `run_finished`,
  with every leaf outcome and failure in between. An interruption can leave out
  some leaves. `RunConfig` has `heartbeat_interval_s` and
  `heartbeat_every_leaves` for the `progress` event.
  `RunSnapshot.observer_errors` counts the exceptions of the observer, except
  one raised on `run_finished`.
- **`CrawlPlan.close(status=...)`** (ADR-017, #196) — ends the run of a plan
  made with a context without executing it, as `cancelled` or `failed`, and
  returns its `RunSnapshot`.
- **Leaf provenance** (ADR-017, #198) — `current_leaf()` returns a `LeafContext`
  in the sink and the leaf callback: the run, the ref and its parent, and the
  root and leaf index. No signature changes.
- **Retry for idempotent POST requests** (#199) — `post(idempotent=True)`, or
  `HttpClientConfig.idempotent_post`, retries a POST like a GET. It is off by
  default. A file or an iterator as `data` is then refused with `ValueError`.
- **Discovery outcomes and run record** (ADR-017, #192) — a source returns
  `EmptyDiscovery(reason)` when there is intentionally nothing to crawl.
  `PluginRunResult.run_record` is a `RunSnapshot` with the run identity, plugin
  and Ladon versions, times, discovery and root counts, failures and a
  `RunStatus`. A discovery error is a `CrawlFailure` with `stage="discover"`.
- **Leaf accounting** (ADR-017, #194) — `RunSnapshot` counts roots and gives
  every selected leaf exactly one outcome: `committed`, `failed`,
  `callback_failed`, `rejected`, `quarantined`, `deferred` or `skipped`. All
  runners set it, also as `RunResult.run_record`. An exception that ends a run
  carries it in the attribute `run_record`, `KeyboardInterrupt` and cancellation
  included.
- **`LeafRejected` and `Quarantined`** — a sink raises `LeafRejected(reason)` for
  a leaf that is not wanted, which is no failure, and returns
  `Quarantined(record, reason)` to keep a doubtful record from the callback.
- **`PluginRunResult.roots`** — one `RootOutcome` with a `RootStatus` for every
  discovered root.
- **`CrawlPlan.top_ref` and `CrawlPlan.expanded`** — the planned ref and the
  number of leaves found before filtering.
- **`exit_code_for()`** (ADR-017, #195) — maps a `RunStatus` to the exit code of
  the CLI.
- **`ladon run-plugin`** (ADR-017, #195) — discovers and runs all roots of a
  plugin from the command line.
- **Generic SES protocol types** — `Ref[RawT]`,
  `Expansion[RecordT, ChildRefT]`, `Source`, `Expander`, `Sink`,
  `CrawlPlugin`, and `CrawlPlan` now preserve concrete adapter types under
  strict type checking. New `OnLeafCallback` / `OnPlannedLeafCallback` type
  aliases and async equivalents let adapter authors annotate callbacks
  precisely.
- **`SyncHttpClientProtocol` / `AsyncHttpClientProtocol`** — public structural
  HTTP client contracts implemented by both native and curl-cffi backends.
- **`run_plugin()` / `async_run_plugin()`** — source-driven whole-plugin
  entry points. They discover roots once, preserve one `RunResult` per root,
  and return aggregate counts and source-indexed errors in `PluginRunResult`.
- **`Verdict` and `FetchPredicate.evaluate()`** — three-valued predicate
  results make `ACCEPT`, `CONTINUE`, and `REJECT` explicit. Rejected candidates
  are excluded from acceptance and fallback selection while remaining sources
  are searched; `AllOf`, `AnyOf`, and `Not` preserve `REJECT` as an absolute
  veto.
- **`rejection_info()`** — optional duck-typed extension point on
  `FetchPredicate` implementations for adding predicate-specific diagnostics
  to `predicate_rejected` decision-event metadata.
- **Run identity** (ADR-017, #191) — all eight runner functions accept a
  keyword-only `context=RunContext(...)` with `run_id`, `parent_run_id`,
  `attempt` and `labels`; a UUIDv4 `run_id` is generated when none is given.
  `current_run()` returns the `RunIdentity` inside a run, runner log records
  gain a `run_id` attribute, and a `CrawlPlan` made with a context executes
  under the identity it was planned with. Planning without a context is the
  exception: it has no identity of its own, leaves `current_run()` as it was,
  and the run starts when the plan is executed.
- **Structured failures** (ADR-017, #193) — `RunResult.failures` and
  `CrawlPlan.failures` hold one `CrawlFailure` per skipped branch, failed leaf
  or failed callback, with its stage, refs, exception, category, `retryable`
  flag and UTC time. Fatal errors still propagate; they are recorded in
  `run_record.failures`.
  `execute_plan*()` raises `ValueError` for a plan holding anything but isolated
  expansion failures.
- **`InputDataError`** — raise it from a sink when the source's data is at
  fault, for example for a withdrawn page. The failure gets
  `reason_category="input_data"` and is logged as a warning.
- **`retryable = True`** on `RequestTimeoutError`, `TransientNetworkError`,
  `RateLimitedError` and `CircuitOpenError`: a later run may succeed.
  `raise ... from result.error` passes it on to the `CrawlFailure`.

### Breaking changes

- **Planned-crawl callback keyword renamed** —
  `execute_plan_sync(..., on_leaf=...)` and `execute_plan(..., on_leaf=...)`
  must now use `on_planned_leaf=`, making their `(leaf_record, leaf_ref)`
  contract distinct from the runners' `(leaf_record, parent_record)` callback.
- **Type of the `client` parameter** — the adapter protocols now pass a
  `SyncHttpClientProtocol` or `AsyncHttpClientProtocol`. An adapter that
  annotates `client` as `HttpClient` or `AsyncHttpClient` still runs, but fails
  a strict type check until it uses the protocol.
- **`RunResult.record` and `CrawlPlan.record` may be `None`** (ADR-017, #197) —
  when a `CancellationToken` stopped the run before the first expander. Without
  a token nothing changes.
- **A plan made with a context runs once** (ADR-017, #196) — a second
  `execute_plan*()` or `close()` raises `PlanAlreadyExecutedError`, a
  `ValueError`, also for filtered plans and copies and after an execution that
  raised. Plans made without a context stay reusable.
- **Executing a plan made with a context checks the plugin** — another `name`
  or `version` than in planning raises `ValueError`. Of the plan's own fields,
  only `leaves` can still be changed; the others are those of the run.
- **A plan made with a context stays in its process** — pickling it raises
  `TypeError`, executing or closing it in a forked process raises `ValueError`,
  and a deep copy cannot be executed. Plan without a context and pass `context=`
  to the execution instead.
- **New `post()` parameter in the client protocols** —
  `SyncHttpClientProtocol` and `AsyncHttpClientProtocol` have the optional
  keyword `idempotent`. A client of your own needs it to pass a type check.
- **Unexplained empty discovery** — zero refs without `EmptyDiscovery` are no
  longer a clean run: `run_record.status` is `discovery_empty` and a warning is
  logged.
- **Discovery errors are returned** — `run_plugin()` and `async_run_plugin()`
  no longer raise an `Exception` from `discover()` or its iterable. They return
  a result without roots, with status `discovery_failed`; the deprecated
  `errors` holds `discovery failed: <message>`. A plugin without expanders now
  raises `ValueError` before discovery.
- **`Source.discover()` and `AsyncSource.discover()`** return
  `Iterable[RefT] | EmptyDiscovery` instead of `Sequence[RefT]`. Code that
  calls them through the protocol must handle the marker.
- **Constructors of the results** — `run_record` is a required keyword-only
  argument of `RunResult`, `PluginRunResult` and `PluginRunResult.from_runs()`,
  and `roots` of the latter two. The field `leaves_persisted` is now called
  `committed`, in the same position. The new fields of `RunSnapshot` are
  required too.
- **A root that is not ready no longer aborts a plugin run** — `run_plugin()`
  and `async_run_plugin()` continue with the next root instead of raising
  `ExpansionNotReadyError`. The root is reported in `roots` and `run_record`, but
  not in `top_refs` and `results`. `run_crawl()`, planning and plan execution
  still raise.
- **`Sink.consume()` and `AsyncSink.consume()`** return
  `RecordT | Quarantined[RecordT]`. Existing sinks still conform. Code that calls
  them through the protocol must handle the wrapper.
- **Async leaves stop early** — after a fatal error, `ExpansionNotReadyError`
  or an interruption, leaves that are still queued no longer reach the sink.
- **Which async error is raised** — if several leaves raise, the fatal error
  that happened first propagates, instead of the first in source order. It also
  wins over an `ExpansionNotReadyError`. Cancellation and other non-`Exception`
  errors still come first.
- **CLI exit codes** (ADR-017, #195) — a run that is not ready exits 75 instead
  of 3, and a run whose every attempted leaf failed, with no root not ready,
  exits 1 instead of 2. Exit 3 now means a failed or empty discovery.

### Changed

- **`ladon run` output** now starts with a `status` line.
- **`resolve_multi()` without `run_id`** uses the current run's ID inside a run,
  instead of a fresh UUID per call. Outside a run nothing changes.
- **`RunRecord.status`** accepts every `RunStatus` value besides `"running"`.

### Deprecated

- **`leaves_persisted`** on `RunResult` and `PluginRunResult` — use `committed`.
  Reading it emits a `DeprecationWarning` and keeps working for one minor
  release.
- **`FetchPredicate.accepts() -> bool`** — use `evaluate() -> Verdict` instead.
  The boolean API remains supported for one full minor release and emits a
  `DeprecationWarning` on every legacy invocation.
- **Reading `errors`** on `RunResult`, `PluginRunResult` and `CrawlPlan` — use
  `failures` instead. For a `PluginRunResult`, `run_record.failures` covers the
  run, and the `failures` of each entry in `results` cover one root.
  Reading emits a `DeprecationWarning` and keeps working for one minor release.
  `errors` is still a required constructor argument and its strings are
  unchanged.

### Removed

- **`RetryableHttpError`** — the deprecated alias for `TransientNetworkError`
  announced for removal in v0.1.0. Three minor releases past that
  announcement, it is removed in this release. Use `TransientNetworkError`
  directly.

### Fixed

- The docstring of `AsyncCurlHttpClient.download()` names `aiter_content()` and
  `aiter_lines()`, and says to close the response with `aclose()` (#212).
- **Async curl proxy rotation under concurrency** — `AsyncCurlHttpClient` now
  passes the proxy chosen by the pool with each request instead of writing it
  into the shared session, so concurrent requests no longer leave through
  another request's proxy or report the wrong one to `mark_failure()` (#210).
- **Backend-agnostic adapter and runner typing** — `Source`, `Expander`,
  `Sink`, their async counterparts, and runner signatures now accept either
  native or curl-cffi factory results under strict type checking.
- **Polite retry pacing** — retries now enforce per-host rate limits, including
  robots.txt `Crawl-delay` overrides, on every attempt and merge that wait with
  Retry-After or backoff into one sleep. The default backoff is now a safe
  `0.5` seconds; explicitly setting zero with retries enabled emits a warning.
- **Consistent runner leaf-exception semantics** — sync crawls now record an
  unexpected non-fatal `Sink.consume()` exception and continue with remaining
  leaves instead of aborting and losing the partial result. Async crawls now
  propagate leaf cancellation instead of silently counting it as a failure.
  The CLI exits with code 2 for a partial run and code 1 if every attempted
  leaf fails and no root was not ready, or a fatal error ends the run.
- **Circuit-breaker HTTP 5xx accounting** — returned 5xx responses now count
  as origin-health failures without changing their `Ok(...)` result contract;
  non-retryable 4xx responses remain successful breaker outcomes.
- **Async politeness under concurrency** — same-host requests now reserve
  rate-limit slots instead of waking in a batch, and HALF_OPEN circuit
  breakers admit exactly one probe. Both guards are cancellation-safe and
  remain independent across hosts.

---

## [0.3.2] — 2026-06-08

### Added

- **`CrawlPlan`** — immutable Phase 1 output carrying `record`, `leaves`,
  and `errors`.  Filter with `excluding(predicate)` or `limited_to(n)`
  before passing to `execute_plan_sync` / `execute_plan`.
- **`plan_crawl_sync` / `plan_crawl`** — Phase 1 only: traverse all
  expanders and return a `CrawlPlan` without calling the sink.
- **`execute_plan_sync` / `execute_plan`** — Phase 3 only: consume an
  existing plan against the sink.  `on_leaf` receives
  `(leaf_record, leaf_ref)` — the leaf ref, **not** a parent record
  (ADR-016).  Optional `on_progress(done, total)` callback for real-time
  progress reporting.
- **`ladon.observability`** — `DecisionEvent` dataclass, `DecisionTracker`
  Protocol, and `NullDecisionTracker` no-op default (same pattern as
  `MetricsBackend` / `NullMetrics` from ADR-009).  All three re-exported
  from the top-level `ladon` namespace.
- **`MultiSourceSink.resolve_multi(run_id=)`** — optional correlation key
  (auto-UUID if omitted) shared across all events from one resolution call.
  Eight event types emitted at five hook points: `source_skipped`,
  `source_failed`, `candidate_accepted`, `candidate_rejected`,
  `predicate_rejected`, `resolved` (`via_fallback=True/False`), `no_result`.
- **`ladon.contrib.sqlite_tracker.SqliteDecisionTracker`** — append-only
  SQLite backend with three indexes (run_id, ref, event), `query()` method
  for post-run SQL analysis, and context-manager support.

### Fixed

- **`MultiSourceSink`** — non-`NotImplementedError` exceptions from
  `_fetch_from_source` are now caught, recorded as `source_failed`, and
  the loop continues instead of propagating.  `NotImplementedError` is
  re-raised to preserve the subclass contract.

---

## [0.3.1] — 2026-05-20

### Added

- **`ladon.mcp.LadonMCPAdapter`** — abstract base class for adapter packages that
  want to expose data-plane MCP tools via `ladon-nous`. Adapters implement
  `adapter_name`, `mcp_tools()`, and optionally `mcp_resources()`, then declare
  themselves via the `ladon.mcp` Python entry-point group. No `fastmcp` import in
  core — only `ladon-nous` requires that dependency.

---

## [0.3.0] — 2026-05-18

### Added

- **`cffi` optional dependency group** — `pip install ladon-crawl[cffi]` installs
  `curl-cffi>=0.11,<1`, enabling the `CurlHttpClient` and `AsyncCurlHttpClient`
  backends for Cloudflare-protected targets (issue #107).

- **`CurlHttpClient` / `AsyncCurlHttpClient`** — sync and async HTTP clients
  backed by curl-cffi.  Mirror all policies of `HttpClient` / `AsyncHttpClient`
  (retries, exponential backoff, circuit breaker, proxy rotation, rate limiting)
  but use TLS fingerprint impersonation (JA3/JA4) to bypass Cloudflare L1+L2
  challenges without browser automation.  Both are exported from `ladon.networking`
  and the top-level `ladon` namespace.

- **`HttpClientConfig(backend=, impersonate=)`** — two new fields select the
  HTTP backend without changing call sites.  `backend="curl-cffi"` (requires
  `impersonate`) returns a `CurlHttpClient` / `AsyncCurlHttpClient` from the
  factory helpers.  Default is `backend="requests"` (unchanged behaviour).

- **`make_http_client()` / `make_async_http_client()`** — factory helpers that
  instantiate the correct sync or async client based on `config.backend`.
  Exported from `ladon.networking` and the top-level `ladon` namespace.

---

## [0.2.0] — 2026-04-25

### Added

- **Async crawling via `async_run_crawl()`** — asyncio-native counterpart to
  `run_crawl()`.  Phase 1 (expander traversal) is sequential `await`; Phase 3
  (sink) issues leaf fetches concurrently behind
  `asyncio.Semaphore(config.async_concurrency)` (default 10).  Each semaphore
  slot covers the full `sink.consume()` + `on_leaf` pair so callbacks are
  naturally isolated.  `LeafUnavailableError` is isolated per leaf (other
  leaves continue); `ExpansionNotReadyError` remains globally fatal.
  `RunConfig` gains `async_concurrency: int = 10`; `AsyncHttpClient` and
  `async_run_crawl` are exported from the top-level `ladon` namespace.

- **`AsyncHttpClient`** — full async HTTP client backed by `httpx`.  Mirrors
  all policies of `HttpClient` (retries, exponential backoff, full-jitter,
  429/503 Retry-After, circuit breaker, proxy rotation, HTTP auth,
  `default_params`, `default_headers`).  `respect_robots_txt=True` raises
  `NotImplementedError` at construction time (deferred to a later release).
  Exported from `ladon.networking` and the top-level `ladon` namespace.

- **Async plugin protocols** — `AsyncSource`, `AsyncExpander`, `AsyncSink`,
  and `AsyncCrawlPlugin` structural protocols (PEP 544, all
  `@runtime_checkable`).  All four are exported from `ladon.plugins` and the
  top-level `ladon` namespace.  The sync protocol hierarchy is untouched.

---

## [0.1.0] — 2026-04-25

### Added

- **HTTP authentication** — `HttpClientConfig(auth=("user", "pass"))` for HTTP Basic Auth;
  `auth=HTTPDigestAuth("user", "pass")` or any `requests.auth.AuthBase` subclass for Digest
  and custom schemes (HMAC signing, OAuth token injection). Wired directly to
  `requests.Session.auth`. Tuple length validated at construction. Bearer tokens and static
  API keys remain in `default_headers` as before.

- **Default query parameters** — `HttpClientConfig(default_params={"api_key": "..."})` injects
  query parameters into every request. Per-request `params` take precedence on key collision,
  matching the same override contract as `default_headers`. Frozen via `MappingProxyType`.
  Useful for API keys that must appear in the query string.

- **`params` kwarg on `post()` and `download()`** — symmetry with `get()` and `head()`;
  merged with `default_params` in the same way.

- **Proxy rotation via `ProxyPool`** — `HttpClientConfig(proxy_pool=RoundRobinProxyPool([...]))`
  rotates through a list of proxies on every request attempt. Custom rotation strategies
  are supported through the `ProxyPool` protocol (`next_proxy()` / `mark_failure()`);
  `mark_failure()` is called on transport errors and rate-limit responses so
  implementations can apply cooldowns or exclusions. Mutually exclusive with `proxies`.
  `validate_proxy(mapping)` is exported from `ladon.networking` as a public helper for
  custom pool implementations.

- **Static proxy support** — `HttpClientConfig(proxies={"https": "http://proxy:8080"})`
  routes all session traffic through a proxy. Follows `requests` conventions;
  SOCKS proxies supported when `requests[socks]` is installed. Proxy URLs are
  validated at config construction time (scheme must be `http`, `https`, `socks4`,
  `socks4h`, `socks5`, or `socks5h`).

- **HTTP 429 / 503 with Retry-After respect** — `HttpClientConfig(retry_on_status=...)`
  automatically retries safe methods on configurable status codes (default `{429, 503}`).
  The `Retry-After` header is honoured in both delta-seconds and HTTP-date forms (RFC 7231
  §7.1.3); capped at `max_retry_after_seconds` (default 300 s). Raises `RateLimitedError`
  when retries are exhausted.

- **Full-jitter exponential backoff** — `HttpClientConfig(backoff_jitter=True)` draws
  each retry sleep from `uniform(0, base × 2^attempt)` instead of the deterministic cap,
  preventing thundering-herd spikes when multiple crawlers restart simultaneously.

- **`RateLimitedError`** — new error class (subclass of `HttpClientError`) with
  `status_code: int` and `retry_after: float | None` attributes; exported at both
  `ladon.networking` and `ladon` levels.

---

## [0.0.1] — 2026-04-17

First public release.

### Added

- **SES pipeline** — Source / Expander / Sink architecture for structured,
  typed web crawls (`runner.py`, `run_crawl()`)
- **`CrawlPlugin` protocol** — typed adapter interface enforcing Source,
  Expander, and Sink roles (ADR-003); `ladon-hackernews` is the canonical
  reference implementation
- **`Repository` + `RunAudit` protocols** — persistence layer with structural
  subtyping; `NullRepository` for dry runs and testing (ADR-006)
- **`LocalFileStorage`** — zero-config file storage backend
- **HTTP client** — circuit breaker, configurable retry/backoff, `robots.txt`
  support (`--respect-robots-txt` flag)
- **CLI** — `ladon run` and `ladon info`; exit codes 0 (success) / 1 (leaf
  errors) / 2 (fatal) / 3 (robots.txt blocked)
- **`RunResult` counters** — `leaves_consumed`, `leaves_persisted`,
  `leaves_failed` (renamed from `leaves_fetched` in this release)
- **`py.typed` marker** — full type checking support (PEP 561)
- **Dual-license model** — AGPL-3.0-only open source + commercial license
  option (`LICENSE-COMMERCIAL`); CLA required for contributors (ADR-010)

### Known limitations

- `RunResult` counter semantics are scheduled for redesign in v0.1.0
  (issue [#62](https://github.com/MoonyFringers/ladon/issues/62)) — the
  current counters are correct but the model will be simplified
- Python 3.11, 3.12, and 3.13 supported; 3.10 and below are not

[Unreleased]: https://github.com/MoonyFringers/ladon/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/MoonyFringers/ladon/compare/v0.3.2...v0.4.0
[0.3.2]: https://github.com/MoonyFringers/ladon/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/MoonyFringers/ladon/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/MoonyFringers/ladon/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/MoonyFringers/ladon/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/MoonyFringers/ladon/compare/v0.0.1...v0.1.0
[0.0.1]: https://github.com/MoonyFringers/ladon/releases/tag/v0.0.1
