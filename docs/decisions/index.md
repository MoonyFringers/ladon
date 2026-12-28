# Architecture Decision Records

This directory contains the Architecture Decision Records (ADRs) for Ladon.
Each ADR documents a significant technical decision: the context, the options
considered, the chosen option, and — crucially — **why** that option was
chosen over the alternatives.

| ADR | Title | Status |
|---|---|---|
| [ADR-001](adr-001-ladon-architecture.md) | Ladon Architecture | Accepted |
| [ADR-002](adr-002-http-status-result-contract.md) | HTTP Result Contract | Accepted |
| [ADR-003](adr-003-plugin-adapter-interface.md) | Plugin Adapter Interface | Accepted |
| [ADR-004](adr-004-ses-protocol-design.md) | Source / Expander / Sink Protocol Design | Accepted |
| [ADR-005](adr-005-asset-storage.md) | Asset Storage (`ladon.storage`) | Accepted — Phase 3 |
| [ADR-006](adr-006-persistence-layer.md) | Persistence Layer (`ladon.persistence`) | Accepted — Phase 3 |
| [ADR-007](adr-007-circuit-breaker.md) | Per-Host Circuit Breaker | Accepted |
| [ADR-008](adr-008-robots-txt.md) | robots.txt Enforcement | Accepted |
| [ADR-009](adr-009-observability.md) | Observability (metrics, structured logs) | Proposed — Phase 3 |
| [ADR-010](adr-010-dual-license-model.md) | Dual-License Model (AGPL-3.0-only + Commercial) | Accepted |
| [ADR-011](adr-011-curl-cffi-cloudflare-bypass.md) | curl-cffi as the Cloudflare-Bypass HTTP Backend | Accepted |
| [ADR-012](adr-012-session-contract-boundary.md) | Session Contract Boundary in `SyncPolicyBase` | Accepted |
| [ADR-013](adr-013-multi-source-fetch-resolution.md) | Multi-Source Fetch Resolution (`MultiSourceSink`, `FetchPredicate`) | Accepted |
| [ADR-014](adr-014-http-client-protocols.md) | Structural HTTP Client Protocols | Accepted |
| [ADR-015](adr-015-generic-ses-protocols.md) | Generic SES Protocol Types | Accepted |
| [ADR-016](adr-016-plan-execute-on-leaf-contract.md) | `execute_plan`'s `on_planned_leaf` Contract and `CrawlPlan.leaves` Representation | Accepted |
| [ADR-017](adr-017-run-telemetry-contract.md) | Run-Telemetry Envelope and Exit-Status Contract | Accepted — v0.4.0 |

## Format

ADRs follow the [MADR](https://adr.github.io/madr/) template.
To propose a new decision, copy `docs/decisions/adr-template.md`,
fill in the sections, and open a PR.
