# Milestone M2: Rust core

Status: IN PROGRESS. Started 2026-12-03.

## Goal

A working MVP-1 core in Rust on Windows: the coordination engine, the store, the router, the hook client,
and the daemon. It must pass the M1 fixtures. The interface is docs/api-v0.md.

## Note on the stop rule

The owner asked for autonomous development on 2026-12-03 while the week 0 measurement continues.
The stop rule still applies to the decision to use MVP-1 every day: if week 0 shows fewer than 1 confirmed
overlap or wrong-location incident each week, MVP-1 stays a research prototype.

## Deliverables

| ID | Deliverable | Files | Owner |
|---|---|---|---|
| M2-A | Coordination engine, passes the 20 scenarios and the review regression cases | `crates/matricis-core/src/coord.rs`, `crates/matricis-core/tests/scenarios.rs` | Codex worker |
| M2-B | Hook client, fail open, 300 ms budget | `crates/matricis-hook/` | Sonnet subagent |
| M2-C | Store (WAL, migrations, integrity check, backup) and router port | `crates/matricis-core/src/store.rs`, `router.rs`, `tests/store_router.rs` | Sonnet subagent |
| M2-D | Daemon: HTTP API, hook mapping, token, Origin check | `crates/matricisd/` | after A and C |
| M2-E | Review, end-to-end test with real Claude Code and Codex hooks, this document | | Opus |

## Exit criteria

- `cargo test --workspace` passes. `cargo clippy --workspace -- -D warnings` passes.
- Hook client: p95 below 50 ms with the daemon on; exit 0 and no output with the daemon off.
- route(): p95 below 200 ms; recall on the frozen question set equal to or better than proto/router.
