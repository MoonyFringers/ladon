---
status: accepted
date: 2026-10-24
decision-makers: [Maintainers]
informed: [Contributors]
refs: [ADR-004, ADR-005, ADR-006, ADR-009, ADR-013, ADR-015, ADR-016, "Issue #190"]
---

# ADR-017 — Run-Telemetry Envelope and Exit-Status Contract

## Context and Problem Statement

Ladon 0.3 cannot give an operator a complete, structured account of what a
run did. A deployment that keeps a relational run ledger is a first
consumer, but every adapter needs the same stable contract for identity, progress, failures, final status, and exit
codes.

The current implementation exposes the gaps directly:

* `src/ladon/runner.py`'s `run_plugin` converts
  `plugin.source.discover(client)` to a tuple and processes that tuple. Zero
  discovered refs therefore produce an empty `PluginRunResult` rather than a
  distinct discovery outcome.
* `RunResult.errors` stores strings whose meaning is encoded by prefixes such
  as `expander branch`, `ref[N] consume failed`, and
  `ref[N] callback failed`. Callers cannot reliably classify those failures
  without parsing presentation text.
* `OnLeafCallback` is `Callable[[LeafRecordT, ParentT], None]`; it carries no
  run identity or leaf provenance.
* `ExpansionNotReadyError` is a member of `FATAL_PLUGIN_ERRORS`. In
  `run_plugin` one not-ready root aborts the whole invocation, because the
  runners re-raise it or do not catch it, and every later root is lost.
* Both async leaf engines create every leaf task up front and only call
  `_raise_first_fatal_outcome` after `asyncio.gather` returns. A fatal leaf
  error does not stop queued leaves from calling `consume()`.
* `src/ladon/cli.py` exits with 3 for `ExpansionNotReadyError`, and with 2
  whenever `leaves_failed > 0` or there are errors, even when every leaf
  failed. Neither is aligned with the exit-status contract adopted here.
* `src/ladon/observability/protocol.py` refers to `MetricsBackend` and
  `NullMetrics` in its docstring, but neither type exists in `src/ladon`. This
  leaves the observability package referring to a contract that has not been
  implemented.

ADR-006 defines `RunRecord`, `Repository`, and `RunAudit`, while keeping
persistence outside the runner. ADR-009 proposes metrics and structured
logging. Neither gives the runner a durable, loss-aware event contract.
Return values alone also cannot show live progress or describe a run that
never returns.

## Decision Drivers

* Every invocation needs a stable identity before work starts.
* A consumer must be able to reconstruct the final run record from events
  without inspecting runner return values.
* Empty discovery, failed discovery, not-ready work, cancellation, partial
  completion, and fatal failure must remain distinguishable.
* Leaf accounting must be exhaustive and mutually exclusive across sync,
  async, and plan/execute runners.
* Failure classification must be structured and conservative by default.
* Live progress and cooperative cancellation must work without putting
  persistence, buffering, or transport policy in core.
* Existing callback signatures must remain compatible.
* CLI and wrapper exit statuses must come from one pure mapping.
* The default path must add no external telemetry dependency.

## Considered Options

* **A — OpenTelemetry as the contract**
* **B — Return-value only**
* **C — Versioned event envelope via a synchronous observer (chosen)**
* **D — Core-owned persistence**

## Decision Outcome

**Chosen: Option C — a versioned event envelope emitted through a
synchronous observer.** Core emits events for external consumers. The event
catalogue, terminal snapshot schema, status precedence, and exception-boundary
matrix are normative and take precedence over explanatory prose.

The decision has seventeen parts.

### 1. Run identity and context

Introduce a frozen `RunContext` with these fields.

* `run_id: str | None = None`, supplied by the caller so a consumer can
  correlate launch failures with a run before the interpreter starts. If
  `context=` is omitted, or `run_id` is None, core generates a UUIDv4 string
  and sets `run_id_generated=True`.
* `parent_run_id: str | None = None` links related runs.
* `attempt: int = 1` identifies the attempt.
* `labels: Mapping[str, str]` defaults to an empty mapping. Core copies it
  into a read-only mapping and treats its keys and values as opaque.
* `cancel: CancellationToken | None = None` carries a cooperative stop signal.
* `observer: RunObserver | None = None` is the sole observer injection point.

All eight exported functions accept keyword-only `context=`: `run_crawl`,
`run_plugin`, `plan_crawl_sync`, `execute_plan_sync`, `async_run_crawl`,
`async_run_plugin`, `plan_crawl`, and `execute_plan`.

`RunIdentity` is the frozen projection of `RunContext` containing
`run_id`, `parent_run_id`, `attempt`, `labels`, and
`run_id_generated: bool`. The mutable cancellation token and observer stay
with the context. The sequencer belongs to the run lifecycle (part 13).
Callers supply a distinct ID for each fresh run.

### 2. Run granularity and root lifecycle

A run covers a single crawl, an entire plugin invocation, or the plan
lifecycle in part 13. Root events belong to the same run and use stable,
zero-based source indices. A single-root crawl or plan uses index 0.
Root events carry root-local totals and use part 8 for status.
Leaf indices are zero-based and root-local. The runner assigns them in
selection order after all selection filters and before dispatch.

### 3. Versioned events

`ladon.run/1` names a Python API. `RunEvent` is the union of frozen
event dataclasses, each with a literal `type` discriminator and the common
header below. Core passes refs and plugin records as opaque objects.
Exporters outside core own serialization to JSON, metrics, and durable records.

* `schema: Literal["ladon.run/1"] = "ladon.run/1"`
* `type`: the event name from the catalogue
* `run_id: str`
* `seq: int`, starting at 1 and incrementing by 1 for every event emitted
  by that run, including events whose observer call raises
* `emitted_at: datetime`, a timezone-aware UTC wall-clock timestamp

#### Schema compatibility

Within `ladon.run/1`, additions may introduce event types or optional payload
fields with defaults. Consumers MUST ignore unknown event types and unknown
fields. `seq` remains contiguous across all event types, including ignored
ones. Consumers MUST validate contiguity using `seq` before filtering by type.
Consumers MUST treat an unrecognized schema version as unsupported and skip
its events without interpreting them as `ladon.run/1`.

A new major schema (`ladon.run/2`) is required to add a required field, remove
or rename a field, change a field's type or meaning, change the closed
`LeafOutcome` partition or `RunStatus` set, or weaken ordering or emission
guarantees.

#### Event catalogue

Guaranteed entries apply when their listed trigger occurs and control remains
with the runner. After an external interruption, finalization is best-effort
under part 12. These guarantees describe emission, which is an attempted
observer call when an observer is installed.

| Type | When emitted | Payload fields and types | Emission |
|---|---|---|---|
| `run_started` | On entry to a fresh run, before work or cancellation checks | `identity: RunIdentity`, `plugin_name: str`, `adapter_version: str \| None` (`getattr(plugin, "version", None)`, an optional plugin attribute), `ladon_version: str`, `top_ref: object \| None`, `started_at: datetime` | Guaranteed |
| `discovery_completed` | On successful materialisation, including empty results | `roots: int`, `outcome: Literal["found", "empty_intentional", "empty_unexplained"]`, `reason: str \| None` from `EmptyDiscovery.reason` for intentional empty | Guaranteed |
| `discovery_failed` | On a discovery `Exception`, including during iteration | `roots: int` yielded before failure, `failure: CrawlFailure` with `stage="discover"` | Guaranteed |
| `planning_completed` | On successful contextual expansion, before the post-expansion check | `expanded: int` | Guaranteed |
| `root_started` | At root admission, before its expansion, or before replaying a context-free plan's failures | `root_index: int`, `ref: object` | Guaranteed |
| `leaf_phase_started` | When final selection for a root is fixed, including a selection of zero | `root_index: int`, `expanded: int \| None`, `selected: int` | Guaranteed |
| `leaf_finished` | Once per terminal selected leaf | `root_index: int`, `leaf_index: int` (zero-based and root-local, in selection order), `ref: object`, `outcome: LeafOutcome`, `ctx: LeafContext \| None` (None for skipped), `record: object \| None` (consume result when available), `reason: str \| None` (required for rejection and quarantine) | Guaranteed |
| `failure` | At an expansion, consume, or callback diagnostic boundary in part 11 | `failure: CrawlFailure`, `root_index: int` for the affected root, `leaf_index: int \| None` (None for expansion, required for consume and callback), `branch_isolated: bool` (matches `failure.branch_isolated`) | Guaranteed for `Exception` paths in the matrix |
| `progress` | At a leaf-terminal checkpoint meeting part 14 thresholds | `counts: RunCounts` | Best-effort heartbeat |
| `root_finished` | Once for each started root, when its work and accounting end | `root_index: int`, `ref: object`, `status: RunStatus`, `counts: RootCounts` | Guaranteed, best-effort on interruption |
| `run_finished` | Once on finalization, from a `finally` block for runner work or by explicit close | `record: RunSnapshot` | Guaranteed, best-effort on interruption |

`LeafOutcome` is the literal union of the seven outcome names in part 7.
One `leaf_finished` type exposes the partition through a single discriminator
and gives every terminal outcome the same indexing and provenance fields.

### 4. Observer semantics

```python
class RunObserver(Protocol):
    def on_event(self, event: RunEvent) -> None: ...
```

`RunContext.observer` supplies the observer. With `None`, delivery is a no-op.
Callbacks run synchronously in `seq` order and are serialized per run, including
in async runners. Concurrent runs have no shared ordering guarantee and may
call a shared observer concurrently. An observer must not block and must
buffer any I/O outside core.

An observer `Exception` follows the matrix in part 11. The finish snapshot
includes observer errors raised before its delivery. An `Exception` raised
while delivering that snapshot is logged under the same per-type rule and
cannot update the snapshot. Observer `BaseException` handling is in part 12.

### 5. Discovery outcomes

`Source` and `AsyncSource` may return `EmptyDiscovery(reason: str)` to
declare an intentional empty result. The event catalogue defines discovery
payloads, and parts 8 and 11 govern status and propagation.

The discovery boundary includes the call and full materialisation of the
iterable. If discovery yields N refs and then raises an `Exception`, the
snapshot records `discovered=N` and the runner discards those refs. They
are absent from `top_refs` and `roots` and contribute nothing to
`roots_skipped`. Root readiness is handled separately by part 10.

### 6. Structured failures

`CrawlFailure` is frozen. Its fields are
`stage: Literal["discover", "expand", "consume", "callback"]`,
`ref: object | None`, `parent_ref: object | None`, `exc_type: str`,
`message: str`, `reason_category: Literal["input_data", "crawler_structural"]`,
`retryable: bool`, `ts: datetime` (timezone-aware UTC), and
`branch_isolated: bool = False`. Ref fields are None when unavailable.
`branch_isolated` is true exactly for isolated expansion failures, including
replayed branch failures from plans. Consume and callback diagnostics use the
same root and leaf indices as their corresponding terminal event.

The category is `input_data` only for `InputDataError` and
`crawler_structural` otherwise. `InputDataError` accepts `retryable=`.
Core reads the first explicit `retryable` attribute on the exception or
along its explicit `__cause__` chain, outermost first, defaulting to False.
The attribute classifies eligibility for a later run independently of
request-level replay. Adapters propagate transience with
`raise ... from result.error` or an explicit `retryable=`; HTTP errors reach
plugins as `Result.error` values. `RequestTimeoutError`, `TransientNetworkError`,
and `RateLimitedError` gain `retryable=True`, and the
`TransientNetworkError` docstring adopts this meaning.

**Amendment (2027-01-02):** `CircuitOpenError` also has `retryable=True`
because the host may have recovered by a later run.

### 7. Leaf accounting and terminal snapshot

Selected leaves form a closed partition. When `accounting_complete=True`,
core guarantees:

```text
selected == committed + failed + callback_failed + rejected
            + quarantined + deferred + skipped
```

`committed` means the consume and callback pipeline completed, or consume
completed and no callback was supplied. `LeafRejected(reason: str)` raised
by `consume()` bypasses the callback and emits the leaf terminal event with
that reason. `Quarantined(record, reason: str)` returned by `consume()`
bypasses the callback and carries the record and reason in the leaf terminal
event. Rejection is neutral; quarantine counts as a successful consume for
rows 5 and 6 of part 8. `Quarantined` is covariant in its record type.

#### Terminal RunSnapshot schema

The terminal telemetry record is a frozen `RunSnapshot`. ADR-006's
mutable audit `RunRecord` remains separate from `RunSnapshot`. Part 16
defines its widened status values. The table gives the event
that first establishes each field or contributes counts beyond their
initial values. Types are non-nullable unless they include None.
Count contributions are cumulative and never decrease.

| Field | Type | Meaning | First set by |
|---|---|---|---|
| `run_id` | `str` | Run identity | `run_started` |
| `run_id_generated` | `bool` | Whether core generated the ID | `run_started` |
| `parent_run_id` | `str \| None` | Related run, when supplied | `run_started` |
| `attempt` | `int` | Attempt number | `run_started` |
| `labels` | `Mapping[str, str]` | Immutable copy of caller labels | `run_started` |
| `plugin_name` | `str` | Plugin name | `run_started` |
| `adapter_version` | `str \| None` | Optional plugin `version` attribute, None when absent | `run_started` |
| `ladon_version` | `str` | Framework version | `run_started` |
| `top_ref` | `object \| None` | Single root ref, or None for a plugin run or legacy plan without a ref | `run_started` |
| `started_at` | `datetime` | UTC run start | `run_started` |
| `discovered` | `int` | Refs yielded by discovery, including discarded refs | `discovery_completed` or `discovery_failed` |
| `roots_started` | `int` | Admitted roots | `root_started` |
| `roots_not_ready` | `int` | Started roots that encountered not-ready, regardless of terminal status | `root_finished` |
| `roots_skipped` | `int` | Discovered roots not admitted for any reason (token, run-wide stop latch, interruption cut-off). Their leaves are outside the partition | `run_finished` |
| `expanded` | `int \| None` | Leaves produced before any selection filters; None if a plan's original count is unknown or a root's expansion never completed. Any such root makes the run total None | `planning_completed` for contextual plans, otherwise `leaf_phase_started`; `root_finished` establishes it if expansion completed and the leaf phase was bypassed, and establishes `expanded=None` when expansion never completed |
| `selected` | `int` | Leaves admitted to the partition after all selection filters, before individual admission | `leaf_phase_started` |
| `committed` | `int` | Leaves completing their pipeline | `leaf_finished` |
| `failed` | `int` | Leaves failing in consume, including fatal failures | `leaf_finished` |
| `callback_failed` | `int` | Leaves failing in their record callback | `leaf_finished` |
| `rejected` | `int` | Leaves explicitly rejected by the sink | `leaf_finished` |
| `quarantined` | `int` | Leaves returned in a quarantine wrapper | `leaf_finished` |
| `deferred` | `int` | Admitted leaves whose sink raised not-ready | `leaf_finished` |
| `skipped` | `int` | Selected leaves denied admission | `leaf_finished` |
| `consumed` | `int` | `committed + callback_failed + quarantined` | Derived from `leaf_finished` |
| `branch_failures` | `int` | Isolated expansion failures, including legacy errors | `failure` for the isolated expansion row in part 11 |
| `failures` | `tuple[CrawlFailure, ...]` | Diagnostic failures in emission order | `failure` or `discovery_failed` |
| `observer_errors` | `int` | Observer `Exception` count through the snapshot cutoff in part 4 | `progress` or `run_finished` |
| `cancel_honoured` | `bool` | Whether a checkpoint observed a set token and stopped further work | `root_finished` for root-local observations, `run_finished` for the run |
| `status` | `RunStatus` | Terminal status from part 8 | `run_finished` |
| `accounting_complete` | `bool` | Whether accounting was completed under part 12. On interruption, recorded outcomes are retained and unfinished work may be unaccounted | `run_finished` |
| `finished_at` | `datetime` | UTC run finish | `run_finished` |

`RootCounts` is a frozen dataclass with `not_ready: bool`,
`cancel_honoured: bool`, `expanded: int | None`, and the `int` fields
`selected`, `committed`, `failed`, `callback_failed`, `rejected`,
`quarantined`, `deferred`, `skipped`, `consumed`, and `branch_failures`.
`RunCounts` is a frozen dataclass with the count fields from the schema,
from `discovered` through `branch_failures`, plus `observer_errors`,
with the same types. Counts start at zero. A known expansion count
satisfies `expanded >= selected`. For a manually constructed plan with
unknown `expanded`, the count is None when that plan's expansion is
included. Each root's expansion contributes once, even when both planning
and selection report it. Progress includes counts accumulated at emission.
A root whose expansion did not complete reports `expanded=None`; a run
total that includes a `None` root expansion is `None`.

After successful discovery with `accounting_complete=True`,
`discovered == roots_started + roots_skipped`.

`RunResult` and `PluginRunResult` add `run_record: RunSnapshot`, equal to
the record in `run_finished`. Each nested `RunResult` shares its plugin
invocation's snapshot. `run_record.committed` is authoritative for the whole
invocation and may differ from either result's `committed` count.
`RunResult.committed` is root-local. Per root, `leaves_consumed = consumed`
and `leaves_failed = failed`, using that root's `RootCounts`. The partition
above replaces the old `leaves_consumed + leaves_failed == total` invariant.
`RunResult.failures: tuple[CrawlFailure, ...]` contains failures for its own
root. `RunResult.record: RecordT | None` holds the first expander's record
when available and is None only when the run stopped before that record was
produced (part 12).

`PluginRunResult.roots: tuple[RootOutcome, ...]` lists each successfully
discovered ref in source order. The frozen `RootOutcome` has
`index: int`, `ref: object`, `status: RootStatus`,
and `record: object | None`, the first expander's record when available.
`RootStatus` is the enum of the `RunStatus` values plus the root-only value
`skipped`, which denotes an unstarted root. `top_refs` and
`results` remain aligned, in source order, for roots that reach the
existing result-returning path. Every admitted root that is cancelled appears
in `roots`, and appears in both `results` and `top_refs` only if it produced a
record. Both compatibility collections omit skipped roots and roots stopped
by not-ready, including not-ready roots with an adapter record. Both are empty
on discovery failure. `PluginRunResult.committed` sums the root-local
`committed` counts in `results`, following the compatibility aggregation rule.
The other compatibility aggregates also sum over `results`, and flattened
compatibility errors preserve their source indices. `run_record` includes
accounting for all roots.

On both result types, `leaves_persisted` delegates to `committed`. Access to
`leaves_persisted` or the string `errors` view emits `DeprecationWarning`.
Both views remain available for one minor release.

### 8. Status and exit codes

Apply the first matching row to the run and independently to each started
root using its local counts and signals. At root scope discovery predicates
are false, `roots_started` is 1, and `roots_not_ready` is 1 if that
root encountered not-ready, otherwise 0. A stop only affects root status
if observed while that root is active. Define
`attempted = committed + quarantined + failed + callback_failed`. A
quarantined return is a successful consume.

| Precedence | Status | Condition |
|---:|---|---|
| 1 | `failed` | Fatal error at this scope under part 11, or explicit close with `failed`. |
| 2 | `cancelled` | Honoured token at this scope, explicit close with `cancelled`, or external interruption under part 12. |
| 3 | `discovery_failed` | Discovery raised an `Exception` under part 11. |
| 4 | `discovery_empty` | Discovery completed with `empty_unexplained`. |
| 5 | `failed` | `attempted > 0`, `failed + callback_failed == attempted`, and `roots_not_ready == 0` (at root scope, the root did not end not-ready). |
| 6 | `not_ready` | `roots_started > 0`, `roots_not_ready == roots_started`, and `committed + quarantined == 0`. |
| 7 | `partial` | Any failed leaf, callback failure, branch failure, or not-ready root. |
| 8 | `done` | All remaining cases, including intentional empty discovery. |

This first-match table assigns exactly one status to every combination of
counts and signals. Rejection contributes to no predicate, and quarantine
contributes only as a successful consume in `attempted` and in row 6. The
`roots_not_ready == 0` condition in row 5 ensures the count-based failure rule
(row 5) never reports a sink's retry-later request as `failed`; a fatal error
(row 1) still does. A run with zero started roots cannot reach
`not_ready`.

`RunStatus` is an enum whose values are the statuses below. The CLI and
wrappers use the pure function `exit_code_for(status: RunStatus) -> int`
for terminal run outcomes. `ladon run` and a new
`ladon run-plugin --plugin MODULE:CLASS` both map their terminal record
through `exit_code_for` for returned records and records attached to
`Exception` propagations, as specified in part 10; pre-run errors (specifier, import, instantiation,
validation) keep exit 1.

| Status | Exit |
|---|---:|
| `done` | 0 |
| `failed` | 1 |
| `partial` | 2 |
| `discovery_failed`, `discovery_empty` | 3 |
| `cancelled` | 4 |
| `not_ready` | 75 |

Schedulers and wrappers need stable exit codes and a distinct retry-later
code, and deployments migrating between engines need comparable codes. The
retry-later code 75 follows the sysexits `EX_TEMPFAIL` convention.

### 9. Leaf provenance without callback changes

`LeafContext` is frozen and created at leaf admission. It holds
`run: RunIdentity`, `ref: object`, `parent_ref: object | None`,
`root_index: int`, `leaf_index: int`, `consume_ms: float | None`, and
`callback_ms: float | None`. The run attempt is available as `run.attempt`.
`root_index` and `leaf_index` equal the values on the leaf's `leaf_finished`
event. Within one attempt of a run, `(root_index, leaf_index)` identifies a leaf;
consumers that store several attempts under one `run_id` also key on `run.attempt`.
Refs are opaque and may repeat, so consumers must not use `ref` to match data
captured during consume or callback work with that event.
Ordinary crawl runners track the
immediate parent ref during expansion (`top_ref` for first-level children). Plan execution sets it to None because
ADR-016's leaf representation omits parents.

The admission snapshot has both durations set to None. The runner sets it
in a `ContextVar` around consume and callback work and resets the token
in `finally` on every exit path. `ladon.current_leaf()` returns None
outside leaf work. Final durations measured with a monotonic clock appear
only in the leaf terminal event's separate snapshot, with None for a stage
that never began. Callback signatures stay the same.

For a thread-pool handoff, capture `contextvars.copy_context()` and run the
work under that copy. An `asyncio` child task copies context at creation,
so a task that outlives the callback sees a stale admission snapshot.

A run-scoped `ContextVar` is exposed as `ladon.current_run() -> RunIdentity | None`.
A fresh telemetry run binds its identity to `current_run()` before `run_started`
and keeps it bound through `run_finished`. Contextual planning and the later execute or
close bind the same identity during their respective calls. Context-free planning leaves
any existing binding in place. The runner resets it in `finally` on every exit path.
Resetting the binding restores the previous value in the runner's own execution
context. A context copied while the run was bound (for example by an `asyncio` task
created inside a callback) keeps the run's identity after `run_finished`.

### 10. Not-ready is control flow

Readiness boundaries and their continuation rules are in part 11. For
`run_crawl`, `async_run_crawl`, and `execute_plan*`, the runner emits
`run_finished` with the status computed by part 8 and then re-raises
`ExpansionNotReadyError` with the terminal snapshot as `run_record`.
For a not-ready root with committed leaves, the status is `partial` in
the absence of a higher-precedence stop. Contextual planning uses the same
snapshot attachment when it re-raises this exception. When several admitted
siblings raise not-ready, the re-raised instance is the one that set the soft
latch first; an exception that set the run-wide stop latch through a fatal
plugin error takes precedence.

`run_plugin` and `async_run_plugin` return their aggregate on the
not-ready path. The CLI and wrappers derive the exit code exclusively
from `exit_code_for(record.status)`, using the result's or exception's
terminal record as appropriate, for records returned or attached to
`Exception`-derived propagations. A non-`Exception` `BaseException` keeps
the interpreter's default exit (130 for Ctrl-C), consistent with part 17.

### 11. Exception boundaries and async latches

The matrix applies to sync and async runners unless a row or note specifies
a difference. **Changed** marks behavior that differs from the current
implementation. Telemetry fields and counters are additions. “Part 8”
in the status column means the accumulated counts and signals determine
status. Use part 6's category rule wherever a diagnostic is emitted.
In the consume rows, the fatal tuple is `AssetDownloadError`,
`PartialExpansionError`, and `ChildListUnavailableError`.
`ExpansionNotReadyError` leaves `FATAL_PLUGIN_ERRORS`.

| Boundary and exception | Event and classification | Counter or signal | Continuation | Root / run status | Propagates? |
|---|---|---|---|---|---|
| Discovery call or materialisation, any `Exception` | `discovery_failed`, discover, part 6 category | `discovered` retains yielded count | Stop run | No root / part 8 discovery predicate | **Changed:** no, return aggregate |
| First expander, any `Exception` except not-ready | `failure`, expand, part 6 category | Fatal signal; no leaf or branch increment | Stop run | `failed` / `failed` | Yes, original type, including ordinary exceptions and both child-list errors |
| Later expander, `PartialExpansionError` or `ChildListUnavailableError` | `failure`, expand, `crawler_structural` | `branch_failures` | Continue with other branches | Part 8 / part 8 | No |
| Later expander, other `Exception` except not-ready | `failure`, expand, part 6 category | Fatal signal; no leaf or branch increment | Stop run | `failed` / `failed` | Yes, original type |
| Any expander, `ExpansionNotReadyError` | Root finish under catalogue; no diagnostic failure | Root not-ready signal | Stop root | Part 8 / part 8 | **Changed:** plugin runners continue with later roots; crawl and planning propagate original type |
| Consume, fatal tuple | `failure`, consume, part 6 category; leaf terminal event | **Changed:** increment `failed` and set fatal signal before queued leaves count as `skipped` | Stop run; already-admitted leaves finish | `failed` / `failed` | Yes, original type; async ordering below |
| Consume, `ExpansionNotReadyError` | **Changed:** leaf terminal event | `deferred`, root not-ready signal | **Changed:** stop root; already-admitted leaves finish | Part 8 / part 8 | **Changed:** plugin runners continue with later roots; crawl and execute propagate original type |
| Consume, `LeafRejected` | **Changed:** leaf terminal event with reason; no diagnostic failure | `rejected` | Continue | Part 8 / part 8 | No |
| Consume, other `Exception`, including `LeafUnavailableError` | `failure`, consume, part 6 category; leaf terminal event | `failed` | Continue | Part 8 / part 8 | No |
| `on_leaf` or `on_planned_leaf`, any `Exception` | `failure`, callback, part 6 category; leaf terminal event | `callback_failed` | Continue | Part 8 / part 8 | No |
| Plan `on_progress`, any `Exception` | Existing warning | None | Continue | Part 8 / part 8 | No |
| Runner validation, `ValueError` or `TypeError` | None | None | Reject call before starting or claiming a run | No new status | Yes, original validation type |
| Observer, any `Exception` | Warning once per event type per run; no diagnostic event | `observer_errors` subject to part 4 cutoff | Continue | Unaffected | No |
| Any boundary, non-`Exception` `BaseException`, including one escaping the async worker boundary defined below | Best-effort finalization under part 12 | Set `accounting_complete=False` and preserve recorded terminal outcomes. Unfinished work may be unaccounted. An interruption delivering `run_finished` attaches the snapshot being delivered unchanged. Within the async worker boundary, set the run-wide stop latch before releasing the slot. The interruption alone supplies no fatal signal | **Changed for async leaf-worker interruptions.** Stop the run and close admission. Today, queued siblings can still enter `consume()` after a worker reports an interruption. Queued leaves denied by the latch count as `skipped` when accounted for | Part 8 / part 8 | Yes, original type |

Validation includes a missing expander chain for crawl or planning, invalid
configuration, and `execute_plan` rejecting an async `on_progress`
callable. Plugin runners validate the expander chain before discovery
(**changed**, previously validated when a discovered root entered crawl).
Plan lifecycle validation is in part 13. A quarantined return is a successful
consume governed by the partition in part 7.

Async discovery awaits the source and materialises its result synchronously.
Async expansion awaits each expander. The async worker boundary is the entire
semaphore-held operation, including observer delivery and accounting for that
leaf. Leaf work uses two independent latches:

* A run-wide stop latch is set by the first fatal plugin error or by any
  non-`Exception` `BaseException` escaping the async worker boundary. Either
  closes admission.
* A per-root soft latch is set when a sink raises not-ready and resets
  before the next root starts.

The worker updates the outcome and sets the applicable latch before releasing
its semaphore slot. A queued worker checks both latches after acquiring a
slot and before `consume()`. Denied leaves become `skipped`; admitted
siblings that raise not-ready each count as `deferred`. A fatal error from
an admitted sibling sets the run-wide stop latch even after the soft latch was set.
Every non-`Exception` `BaseException` escaping the async worker boundary
sets the run-wide stop latch before the slot is released. Already-recorded
terminal outcomes are preserved. Unfinished work falls under incomplete
accounting (part 12). Setting the latch for interruption alone supplies no
fatal signal. Apply row 1 of part 8 if it independently matches at the
relevant scope. The run-wide stop latch never resets. Sync runners apply the
same stop rules without queued workers.

After accounting, async runners re-raise the exception that first set the
run-wide stop latch for a fatal plugin error (**changed** from the current input-order scan). A non-`Exception`
`BaseException` retains propagation priority over every `Exception`.
The matrix and part 8 govern finalization and status. Propagated runner
exceptions after run start carry the terminal snapshot as `run_record`
when finalization can produce one.

### 12. Cooperative cancellation and incomplete accounting

`CancellationToken` provides thread-safe `cancel()` and `cancelled`.
Core checks it at these exact checkpoints.

1. Before discovery.
2. Before planning or implicit expansion.
3. After discovery materialisation.
4. After expansion.
5. At each root admission.
6. At each leaf admission. Async workers check after acquiring the
   semaphore slot and before `consume()`, alongside the latches.

Checkpoints apply only to phases the invocation reaches. The post-phase
checks run after either normal completion or an `Exception` from the phase,
before acting on its outcome. An observed token stops further admission, even when no work remains,
sets `cancel_honoured=True`, and leaves already-admitted leaves to finish.
Selected leaves denied admission are terminal `skipped`; known roots
denied admission contribute to `roots_skipped` under part 7. A token set
after final admission affects status only if a checkpoint remains and
observes it. Otherwise `cancel_honoured=False` and natural status applies.
Part 8 assigns exit 4 when cancellation wins and gives fatal errors
precedence. Core supplies the checkpoints; callers own the trigger.

At checkpoint 6 the order is: run-wide stop latch, then per-root soft
latch, then token. A leaf denied by a latch is not an observation of the
token. In sync runners, the leaves remaining after a root's not-ready stop
are denied by the soft latch without a token check.

A cooperative stop returns normally unless an independent exception must
propagate under part 11. Direct crawl or plan execution returns
a `RunResult` with the first expander's record when available, including a
record supplied by an existing plan. Cancellation before the first expander
produces a record returns `record=None`. Plugin runners return their aggregate
with the cancelled-root membership defined in part 7. Contextual planning
returns the terminal plan defined in part 13.

Async internal task stops count as denied admission even if the runner uses
task cancellation internally. Incomplete accounting is reserved for external
non-`Exception` `BaseException` signals, including `KeyboardInterrupt`,
`SystemExit`, external `asyncio.CancelledError`, or an observer raising
such an exception. Then `accounting_complete=False`, observed counts are
lower bounds, and unfinished leaves may be unaccounted. Finalization and
its events are best-effort; status still follows part 8. If delivering
`run_finished` itself raises such an exception, the snapshot attached to the
propagated exception as `run_record` is the snapshot that was being
delivered, unchanged. It cannot reflect an interruption in its own delivery,
and the runner makes no second finish attempt.

Entry order for plugin runs (`run_plugin*`) is: `run_started`, checkpoint 1,
discovery, checkpoint 3, then per root checkpoint 5 (if denied, the root
counts in `roots_skipped` and emits no root events), `root_started`,
checkpoint 2, expansion, checkpoint 4, and leaf admission (checkpoint 6).
A direct crawl starts with `run_started` and checkpoint 5. If
admission is denied, it emits no root events. If admitted, it follows the plugin root
sequence from `root_started`. `plan_crawl*` with a context emits
`run_started`, checkpoint 5, `root_started`, checkpoint 2, expansion,
`planning_completed(expanded)`, and checkpoint 4; it has no discovery and so
no checkpoints 1 and 3. `execute_plan*` for a contextual plan resumes the
root admitted at planning and skips checkpoints 2, 4 and 5 (no repeated root
admission or expansion), going straight to leaf admission (checkpoint 6). Executing a context-free plan starts a fresh run with the
supplied context or a generated identity. After `run_started` and checkpoint 5, an
admitted root emits `root_started`, replays any expansion failures, and emits
`leaf_phase_started` before leaf admission at checkpoint 6. Cooperative
cancellation does not interrupt expansion mid-root.

### 13. Plan and execute as one run

A plan created by `plan_crawl*` with a context owns a shared lifecycle.
It is a private `CrawlPlan` field declared with `compare=False, repr=False`
and carried by `dataclasses.replace`, `excluding()` and `limited_to()`, so
every family member references the same object. It holds the bound context,
counters, root state, sequencer, and the planning plugin's `name` and
`getattr(plugin, "version", None)` value. `execute_plan*`
raises `ValueError` before claiming or emitting for a plan whose `context`
is set but which has no lifecycle (that is, a hand-built plan). A plan
carrying a lifecycle is contextual regardless of its `context` value;
`execute_plan*` rejects with `ValueError`, before claiming or emitting, a
plan whose lifecycle and `context` disagree (including `context=None`).
`execute_plan*` first validates the plan's lifecycle and context metadata,
including whether `plan.context` is the lifecycle's bound context object. It
then checks whether the lifecycle is already claimed, then runs the remaining
preflight checks before atomically taking the claim. One
`execute_plan*` call or `plan.close(status=...)` may claim its terminal
transition. The check-and-mark is atomic, and in async execution happens
before the first `await`. The first valid caller wins and keeps the claim
even if execution raises. Once the lifecycle and context metadata have been validated, every later execute or close on any family
member raises `PlanAlreadyExecutedError(ValueError)` with no emission, even if
its remaining preflight checks (such as plugin matching) would fail.
For an open contextual plan, `execute_plan*` raises `ValueError` before
claiming or emitting if the supplied context is a different object or the
execution plugin's `name` or `getattr(plugin, "version", None)` value differs
from the captured value. A fresh plugin instance with equal name and version
is allowed. Omitting `context=` or passing the identical object uses the
bound context.

`plan.close(status=...)` accepts only `cancelled` and `failed` for an
open contextual plan. These represent deliberate abandonment and caller-known
failure, respectively. It finalizes under part 8 by emitting `root_finished`
then `run_finished` (the status rows apply at root scope too), with
`accounting_complete=True` under ordinary delivery. No leaves are
selected. Closing a context-free plan or supplying another status raises
`ValueError`. An unexecuted, unclosed contextual plan leaves an open run.
An external store detects it by the missing `run_finished` and heartbeat
silence, as it would a crashed run.

A context-free plan is reusable. Each execution starts a fresh run using
the supplied execution context or a generated identity. Context-free planning
emits no events. Its exceptions propagate unchanged.

`CrawlPlan` gains defaulted metadata for `context`, `top_ref`,
`expanded: int | None` (None when unknown), and
`failures: tuple[CrawlFailure, ...]`. Filtering preserves this metadata.
`CrawlPlan.record` allows None for terminal plans stopped before expansion.
Each structured plan failure must have `stage="expand"` and
`branch_isolated=True`. Execution preflight rejects any other structured
failure with `ValueError` before claiming the plan or emitting events.
Structured planning failures retain their original timestamps.

`errors` remains a deprecated constructor field. Reading it emits
`DeprecationWarning`. A legacy plan with `errors` and empty `failures`
contributes one `CrawlFailure` per string, in order, with `stage="expand"`,
`reason_category="crawler_structural"`, `branch_isolated=True`, `ref=None`,
`parent_ref=None`, `retryable=False`, `exc_type="LegacyExpansionError"`, and
the original string as `message`. Every conversion uses the executing run's
UTC `run_started.started_at` as `ts`. This yields `partial` under part 8 when
no higher rule applies. When both fields are populated, `failures` is
authoritative for accounting and `errors` contributes no duplicate failures.
Legacy strings remain available in compatibility output.

#### Event order

The following sequences show emission order on each path. Within a leaf
phase, a diagnostic from a leaf precedes its `leaf_finished`, and
`progress`, when due, follows the terminal event that triggered it.
Concurrent leaves may interleave. The catalogue governs optional phases and
best-effort finalization.

1. **Direct crawl or plugin run.** `run_started` → discovery event for
   plugin runs that enter discovery → for each admitted root,
   `root_started` → expansion `failure` events, if any →
   `leaf_phase_started` if the leaf phase is reached → leaf events →
   `root_finished` → after the last root, `run_finished`. The direct
   single-root crawl uses the same root sequence without discovery.
2. **Contextual plan then execute.** Planning emits `run_started` →
   `root_started` → expansion `failure` events, if any →
   `planning_completed`. Execution continues with `leaf_phase_started`
   → leaf events → `root_finished` → `run_finished`. The contextual
   root was admitted at planning time. The leaf phase fixes `selected`
   after filtering the chosen variant by `excluding()`, `limited_to()`,
   and the execution `leaf_limit`.
3. **Context-free plan executed with a context.** `run_started` →
   `root_started` → replayed expansion `failure` events, if any →
   `leaf_phase_started` → leaf events → `root_finished` →
   `run_finished`. Execution without an explicit context uses the same
   sequence. The run emits no `planning_completed`.
4. **Planning that raises.** After validation, contextual planning emits
   `run_started` → `root_started` if admitted → any expansion
   `failure` events from the matrix → `root_finished` if started →
   `run_finished` → propagation. A raise during expansion omits
   `planning_completed`. Preflight rejection and context-free planning
   emit nothing. A cooperative stop during contextual planning finalizes
   the run through the same root and run finish events and returns a
   terminal, already finished plan with empty `leaves` and the terminal
   snapshot as `run_record`. Executing it raises `PlanAlreadyExecutedError`.
   A stop at checkpoint 5 emits only `run_started` and `run_finished`.
   A stop at checkpoint 2 also emits `root_started` and `root_finished`.
   At either checkpoint the plan has `record=None` and omits
   `planning_completed`. When checkpoint 4 observes the token after
   successful expansion, the plan retains the first expander's record and
   `planning_completed` precedes `root_finished` and `run_finished`.
5. **Contextual plan closed without execution.** The planning prefix from
   sequence 2 is followed by `root_finished` and `run_finished` from
   `close()`. No leaf phase starts.

Expansion diagnostics always follow `root_started`, including diagnostics
replayed from a plan. At a stop before selection the remaining leaf-phase
events are omitted. At a stop after selection, the partition accounts for
denied leaf admissions. The expansion count for an admitted, context-free
plan is available even if a stop bypasses its leaf phase.

### 14. Progress and heartbeat

`RunConfig.heartbeat_interval_s: float | None = 30.0` uses a monotonic
clock. `RunConfig.heartbeat_every_leaves: int | None = 100` counts newly
terminal leaves. Each threshold is positive when enabled, and None disables
it. At leaf-terminal checkpoints only, emit `progress` if either enabled
threshold has elapsed or been reached since the last emitted progress
snapshot, or since run start if there has been none. Emission resets both
thresholds. A snapshot holds current cumulative run counts (part 7).
Existing plan `on_progress` callbacks are independent and unchanged.

There is no timer thread or guaranteed maximum gap between events.
Consumers set their own stall threshold because a single leaf can take
longer than the configured interval.

### 15. Field mapping

The consumer maps the Python records and events to its own representation,
such as a relational run ledger.

### 16. Amendments to earlier decisions

* **ADR-004** has three rules superseded here. Parts 10 and 11 replace the
  globally premature `ExpansionNotReadyError` rule for expanders and sinks
  with root-local stopping and continuation in plugin runs. Direct crawls,
  planning, and plan execution retain propagation for raised not-ready
  exceptions. Part 5 and the protocol amendment below replace
  the `Sequence` discovery return contract. Part 7 replaces the unconditional
  callback after every successful consume by bypassing it for a quarantined
  return. The remaining ADR-004 rules stand, including expansion isolation
  and per-root limits.
* **ADR-005** retains the `Sink.consume(ref, client)` arguments and
  construction-time storage injection. Its signature-stability constraint
  permits the return-type widening below.
* **ADR-006** retains its mutable audit `RunRecord`, `Repository`, and
  `RunAudit` APIs, except that `RunRecord.status` widens to the `RunStatus`
  values plus `running`. Part 7 defines the telemetry snapshot. ADR-017
  supplies the event-emission half of ADR-006's deferred Option C; queueing
  and persistence stay outside core.
* **ADR-009** derives only run-level and leaf-level metrics from run events.
  HTTP request count and duration remain at ADR-009's HTTP client boundary.
  Runner log records take the run ID from `current_run()`.
  `DecisionEvent.run_id` uses the explicit resolver ID when non-empty and
  otherwise follows the `resolve_multi()` fallback below. ADR-017 amends ADR-009's signature constraint to permit
  optional keyword-only `context=` on the entry points in part 1 and the Sink
  return-type widening below. Existing positional parameters and callback
  signatures are preserved.
* **ADR-015** amends `Source.discover()` and `AsyncSource.discover()`. Both
  are currently typed to return `Sequence`, although the runners already
  accept any iterable at runtime. This ADR widens the return type to
  `Iterable[RefT] | EmptyDiscovery` for both protocols. As today, the awaited async
  method may return a lazy synchronous iterable, which the runner
  materialises synchronously. An async iterable is outside that return
  contract. Both Sink protocols widen their result to
  `RecordT | Quarantined[RecordT]`. The covariance of `Quarantined` preserves
  the covariance of the Sink result.
* **ADR-016** adds plan metadata and lifecycle semantics in part 13 while
  retaining the leaf representation and callback contract.

Field-level resolution outcomes are deferred to a follow-up ADR.
`resolve_multi()` keeps its signature; when `run_id` is empty it uses
`current_run().run_id` if `current_run()` returns an identity, otherwise a fresh
UUID.

#### Public names

`ladon.run` exports `RunContext`, `RunIdentity`, `RunObserver`, `RunEvent`,
`RunSnapshot`, `RunStatus`, `RootOutcome`, `RootStatus`, `RootCounts`,
`RunCounts`, `LeafContext`, `LeafOutcome`, `CrawlFailure`, `EmptyDiscovery`,
`LeafRejected`, `Quarantined`, `InputDataError`, `PlanAlreadyExecutedError`,
`CancellationToken`, `current_leaf`, `current_run`, and `exit_code_for`. It also exports
every concrete event class. The class name is the CamelCase of its event
type with an `Event` suffix (for example, `RunStartedEvent` and
`LeafFinishedEvent`). All of these names are re-exported from `ladon` and
listed in `ladon.__all__`. `LeafRejected` and `InputDataError` directly
subclass `Exception`.

### 17. Breaking changes

These changes ship in v0.4.0, the minor-release breaking-change boundary
under SemVer 0.x.

* `not_ready` moves from exit 3 to exit 75.
* Total leaf failure moves from exit 2 to exit 1 when part 8 reaches the
  count-based failure rule.
* Unexplained empty discovery changes from success (exit 0) to
  `discovery_empty` (exit 3).
* Both plugin runners return on discovery failure and continue past a
  not-ready root, subject to the stop rules in part 11.
* Async fatal exception selection follows the latch ordering in part 11.
* `Source.discover()` and `AsyncSource.discover()` widen their return type
  from `Sequence` to `Iterable[RefT] | EmptyDiscovery`. This is a typing-level
  break for direct callers of `discover()`.
* `Sink.consume()` and `AsyncSink.consume()` widen their return type to
  `RecordT | Quarantined[RecordT]`. Direct callers must narrow the union
  before using the return value as a record.
* `RunResult.record` widens to `RecordT | None` for cooperative cancellation
  before a record exists. `CrawlPlan.record` also allows None for terminal
  contextual plans cancelled before expansion.
* An interruption in an async leaf worker now closes admission for queued
  leaves.
* Ctrl-C (`KeyboardInterrupt`) during a run is incomplete accounting under
  part 12, not a cooperative cancellation. The CLI's exit for an interrupted
  run is the interpreter default (130) and is unchanged.
* The `leaves_persisted` and string `errors` compatibility views emit
  `DeprecationWarning` on access and remain available for one minor release.

### Consequences

* **Good**: Every record can be correlated with its ref, run, and attempt
  without adapter callback changes.
* **Good**: Consumers can distinguish unexplained empty discovery from a
  successful run with no work.
* **Good**: Unclassified failures take the conservative structural category.
* **Good**: Live progress, heartbeat detection, and safe cooperative stopping
  are possible without core knowing about deployment infrastructure.
* **Good**: One not-ready root no longer discards the rest of a plugin run.
* **Good**: A fatal async leaf stops queued leaves from calling `consume()`.
* **Good**: One exit-code mapping keeps wrappers and the CLI consistent.
* **Good**: Core retains no database, telemetry SDK, exporter, or delivery
  dependency.
* **Bad**: v0.4.0 carries the breaking changes listed in part 17.
* **Bad**: `ContextVar` provenance is implicit. A callback that hands work to
  its own thread pool must copy the context explicitly.
* **Bad**: A synchronous observer runs on the hot path, so a slow observer can
  slow the crawl despite the non-blocking contract.
* **Bad**: `leaf_finished` may carry a large record.
  Retention, sampling, and buffering are observer responsibilities, and
  careless implementations can consume excessive memory.
* **Bad**: Heartbeats are opportunity-based, so a single long `consume()`
  produces silence that a consumer cannot distinguish from a hang without its
  own policy.

### Confirmation

Implementation tests tracked by issues #191 through #198 must reconstruct
the terminal snapshot from events for each status and verify the leaf
partition in sync, async, and plan/execute paths. Cover these cases.

* All precedence rules, including cancellation with total attempted-leaf
  failure yielding `cancelled` and fatal with cancellation yielding
  `failed`. Check mixed readiness, committed leaves on a not-ready root,
  zero started roots, and neutral rejected leaves, and quarantined leaves counting as
  successful consumes for rows 5 and 6. 500 quarantined leaves plus 1 failed
  leaf yields `partial`. A failed leaf
  followed by a not-ready leaf in a single-root run yields `not_ready`.
* Contextual plan families share one claim. A second execute raises with
  no events. Closing an abandoned plan emits exactly one `run_finished`
  and prevents later execution through any variant. A different context
  object, a different plugin name, or a different plugin version each raises
  `ValueError` without emission or a claim. A fresh instance with equal name
  and version can then execute and claim the plan.
* Cooperative cancellation at checkpoint 5 returns `record=None` for a
  direct crawl and emits `run_finished(cancelled)` without root events.
  At checkpoint 2 it returns `record=None` and also emits `root_started`
  and `root_finished(cancelled)`. In both cases contextual planning returns
  an already finished plan with `record=None` and empty `leaves`, and later
  execution raises `PlanAlreadyExecutedError` without emission. In plugin
  runs a root denied at checkpoint 5 is skipped, and a root cancelled at
  checkpoint 2 appears in `roots` as cancelled with no record and is absent
  from both `results` and `top_refs`. A root cancelled after successful
  expansion retains its record and appears in both aligned collections.
* All five event sequences in part 13, with contiguous `seq`, stable identity,
  and final selection published only at leaf-phase entry.
* Both async latches at concurrency 1. A fatal first leaf is failed before
  queued leaves become skipped. A not-ready first leaf is deferred, queued
  leaves of that root are skipped, and the next root can run.
* At concurrency 1, an observer raising `KeyboardInterrupt` during the first
  `leaf_finished` closes admission before the worker releases its slot.
  The first terminal outcome is retained, no queued leaf enters `consume()`,
  and best-effort finalization reports `accounting_complete=False` before
  propagation.
* A not-ready leaf followed by a set token, in sync and async, produces the
  same status (`not_ready` for a single-root run with no commits).
  Specifically, select two leaves, use async concurrency 1, and set the token
  when observing the first leaf's `leaf_finished` with `outcome="deferred"`. The second leaf is `skipped`,
  `cancel_honoured=False`, and the terminal status is `not_ready` in both
  modes.
* A legacy errors-only plan with successful leaves remains `partial`.
* Callback isolation for `AssetDownloadError`, and observer exception
  isolation with unchanged run status and one warning per event type.
* Discovery yielding refs and then raising preserves the yielded count,
  discards those refs, and returns `discovery_failed`.
* Incomplete accounting for external interruption and normal accounting for
  internally denied async work.

## Pros and Cons of the Options

### A — OpenTelemetry as the contract

Emit spans and metrics using OpenTelemetry conventions, then derive run
history from those signals.

* **Good**, because OpenTelemetry has an established ecosystem and existing
  exporters.
* **Good**, because distributed tracing would be available through the same
  instrumentation.
* **Bad**, because spans may be sampled or delivered best-effort, while a run
  ledger requires every run, including incomplete ones.
* **Bad**, because OpenTelemetry has no native semantics for intentional empty
  discovery, failure categories, leaf partitions, or this exit-code contract.
  Those would still be Ladon-specific attributes.
* **Bad**, because making it the contract would add an OpenTelemetry API
  dependency to contracts-only core, contrary to ADR-006.

OpenTelemetry remains possible as an exporter behind `RunObserver`; it is not
the source of truth.

### B — Return-value only

Enrich the public results, keep the runner silent, and let callers
persist the result after return.

* **Good**, because it is the smallest API addition and resembles ADR-006's
  caller-driven `RunAudit` flow.
* **Good**, because it requires no observer protocol.
* **Bad**, because a result exists only if the process returns. Abrupt
  termination and stalled work produce neither a finish record nor progress.
* **Bad**, because a live operator view and cooperative stop both require
  information from inside the loop.
* **Bad**, because per-leaf provenance would still require a hook or callback
  signature changes.

### C — Versioned event envelope via a synchronous observer

* **Good**, because start, progress, failure, leaf, and finish events form a
  complete reconstruction contract without requiring core persistence.
* **Good**, because the no-op default keeps ordinary library use lightweight.
* **Good**, because one synchronous protocol serves both sync and async
  runners.
* **Neutral**, because consumers needing durable delivery must implement
  buffering outside core.
* **Bad**, because observer calls add hot-path work and malformed observers
  require isolation and error accounting.

### D — Core-owned persistence

Ship a store, schema, migrations, and direct writes from Ladon core.

* **Good**, because adapter authors would need little integration work.
* **Good**, because core could enforce one durable representation directly.
* **Bad**, because it breaks ADR-006's contracts-only boundary.
* **Bad**, because deployments could end up with a second authoritative run
  database.
* **Bad**, because core releases would become coupled to database migrations.

Storage belongs behind an extension boundary so deployments can replace it
without a core release. Which extension package owns storage and exporters is
a separate decision that has not yet been written.

## More Information

Tracking issue: [#189](https://github.com/MoonyFringers/ladon/issues/189).

Implementation is split across
[#191](https://github.com/MoonyFringers/ladon/issues/191),
[#192](https://github.com/MoonyFringers/ladon/issues/192),
[#193](https://github.com/MoonyFringers/ladon/issues/193),
[#194](https://github.com/MoonyFringers/ladon/issues/194),
[#195](https://github.com/MoonyFringers/ladon/issues/195),
[#196](https://github.com/MoonyFringers/ladon/issues/196),
[#197](https://github.com/MoonyFringers/ladon/issues/197),
and [#198](https://github.com/MoonyFringers/ladon/issues/198).
Related work includes opt-in retries in
[#199](https://github.com/MoonyFringers/ladon/issues/199) and atomic expansion in
[#200](https://github.com/MoonyFringers/ladon/issues/200).
The structured resolution work in
[#201](https://github.com/MoonyFringers/ladon/issues/201) and per-asset
accounting in [#202](https://github.com/MoonyFringers/ladon/issues/202)
depend on follow-up ADR work. The leaf partition remains in part 7.

Per-asset outcome accounting is deferred to a follow-up ADR that must keep
storage and deduplication decisions with the plugin (ADR-005). Until then,
an `AssetDownloadError` escaping `consume()` follows the consume row of
the exception-boundary matrix.

Open questions:

* Should `exit_code_for` distinguish 100% leaf failure from a fatal exception,
  although both currently map to 1, or are `RunStatus` and structured failures
  sufficient? The proposal is that they are sufficient.
* Should consumer-specific label keys be namespaced to keep core free of
  deployment vocabulary?
