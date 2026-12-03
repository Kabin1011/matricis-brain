# Milestone M2: Rust core

Status: DONE 2026-12-03 (core). Installation for daily use is M3.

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

## Result

| Check | Result |
|---|---|
| `cargo test --workspace` | 83 pass, 0 fail |
| `cargo clippy --workspace --all-targets -- -D warnings` | clean |
| Python spec tests (`spec/tests`) | 22 pass |
| Differential test Rust vs Python reference (`spec/difftest/difftest.py`) | 0 mismatches in 7,000 random event sequences |
| Hook client p95, daemon on (release) | 24 ms (threshold 50 ms) |
| Hook client, daemon off (release) | p50 13 ms, exit 0, no output |
| Replay of real recorded Claude Code payloads through hook and daemon | deny, neighbour context and release after SessionEnd work; approximately 15 ms per call |

### Review findings (orchestrator)

1. Differential testing found one defect in BOTH the Python reference and the Rust port: when one owner session
   blocked two paths, only one path was reported, and in Python the choice depended on set order. Now one BLOCK
   for each owner lists all blocked paths, sorted.
2. With the daemon off, the hook took approximately 320 ms, because a TCP connect to a closed port on Windows waits
   for the budget. Fix: the daemon holds `daemon.lock` open with no sharing; the hook checks it first and exits at once.
3. A real Claude Code end-to-end test with two headless sessions was not possible: `claude -p` had no valid login
   on this machine. The replay of real recorded payloads is the substitute. No Codex payload is recorded yet.

### Known gaps (input for M3)

- Shell writes are not detected yet (file watcher and PostToolUse git snapshot).
- `Coordinator` has no heartbeat operation and no getters; the daemon uses work-arounds.
- Index and route share one database lock, so a long index run delays hook writes.
- PreToolUse WARN context repeats on each write.
- No installer: hooks, autostart at logon, and the `matricis` CLI are not done.
- Router recall does not meet the MVP-1 thresholds (M1 addendum).
