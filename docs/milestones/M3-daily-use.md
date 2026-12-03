# Milestone M3: daily use on the owner's machine

Status: DONE 2026-12-04. Install on the owner's machine is an owner action.

## Goal

Make the M2 core usable every day without manual steps: one install command, a daemon that starts at logon,
a command line tool, detection of shell writes, and a decision on the router.

## Live test with real Claude Code sessions (2026-12-04)

Setup: release binaries, a temporary git repo with `src/a.py` and `src/b.py`, hooks loaded with
`claude -p --settings <file>` (the global settings were not changed). Session A edited `src/a.py`, then ran
`sleep 100`. While A was live, session B started.

| Step | Expected | Result |
|---|---|---|
| B edits `src/a.py` (claimed by A) | deny | Denied. Reason: "Matricis: src/a.py is claimed by another live session (...)". File not changed. |
| B starts | context about other live sessions | "1 other live session(s) work in this repo ..." |
| B edits `src/b.py` (same folder) | allow with NEIGHBOUR context | Allowed. Context: "NEIGHBOUR with ... on src/a.py". |
| A ends, then C edits `src/a.py` | allow | Allowed. Claim was released at SessionEnd. |

Result: PASS. This replaces the payload replay of M2 as the end-to-end proof for Claude Code.
Codex is not tested live yet.

## Deliverables

| ID | Deliverable | Path | Owner |
|---|---|---|---|
| M3-1 | `matricis` CLI: install and uninstall of hooks (Claude Code and Codex, with backup), autostart at logon, daemon start, stop and status, route, index | `crates/matricis-cli/` | Sonnet subagent |
| M3-2 | Daemon: shell-write detection with a git snapshot at PostToolUse, a separate read connection, no repeat of the same WARN context | `crates/matricisd/`, `crates/matricis-core/` | Sonnet subagent |
| M3-3 | Router experiment: unit summaries written once by a small LLM, measured on the frozen blind set | `proto/router/` | Sonnet subagent |
| M3-4 | Review, live test, this document | `docs/milestones/` | Opus (orchestrator) |

## Rules

1. ASD-STE100 English. No emoji.
2. Hooks fail open. The installer makes a backup before each change and keeps all other hooks.
3. No private data in the repository. Router output that names private files goes to `%USERPROFILE%\.matricis\` only.
4. Do not tune the router on the frozen blind set. Report each variant once.

## Exit criteria

- `cargo test --workspace` and clippy pass. Python suites pass.
- `matricis install --dry-run` shows the exact changes. `matricis install` is run by the owner.
- A shell write to a claimed file gives an ALERT in a live test.
- The router decision (keep FTS5, add LLM summaries, or drop routing from MVP-1) is written here with numbers.

## Result

### Tests

| Check | Result |
|---|---|
| `cargo test --workspace` | 145 pass, 0 fail (M2: 83) |
| `cargo clippy --workspace --all-targets -- -D warnings` | clean |
| Python: spec 22, router 33, week 0 12 | all pass |
| Differential test Rust vs Python reference | 0 mismatches |

### Live test 2: shell write to a claimed file (2026-12-04)

Session A edited `src/a.py` (auto claim), then ran a 90 s command. Session B ran
`echo ... >> src/a.py` in its shell. Daemon started and stopped with `matricis daemon start|stop`.

| Step | Expected | Result |
|---|---|---|
| `matricis status` while A runs | 1 session, 1 claim | 1 session ACTIVE, claim `src/a.py` |
| B PostToolUse after the shell write | ALERT to the writer | "ALERT: your shell command changed files that other live sessions claim: src/a.py ..." |
| A next tool call | ALERT to the owner, once | "ALERT: session ... changed src/a.py with a shell command. You claim this file. Read it again before you edit it." |

Result: PASS. A shell write is not blocked (by design), but both sessions know about it.

Cost: the git snapshot takes approximately 80 ms (median, mostly `git.exe` start time on Windows). It runs at
PreToolUse and PostToolUse of each shell tool, so each shell call is approximately 160 ms slower. The snapshot
stops after 150 ms (`git_timeout_ms`) and detection is then skipped (fail open).

### Router experiment (M3-3)

Weights were fixed before the run (path 3, summary 1, behaviour 1). Each variant ran once on each set.

| Router | Blind ALL @1 / @5 (n=14) | Draft ALL @1 / @5 (n=15) |
|---|---|---|
| Baseline (BM25 over file paths) | 0.14 / 0.57 | 0.13 / 0.47 |
| FTS5, deterministic summary (M1) | 0.36 / 0.64 | 0.47 / 0.60 |
| FTS5 + behaviour text from a small LLM | 0.71 / 0.79 | 0.47 / 0.73 |

- Cost: 61 LLM calls (one for each unit), approximately 72k input tokens, once. A re-run calls the LLM only
  for units with a changed source hash. Route latency stays below 1 ms.
- recall@5 0.79 against the threshold 0.80: one question short. Gain over baseline +0.21: met.
- n = 14. The result is a direction, not a proof. A second blind set is necessary before the router is called done.

### Decision

Keep routing in MVP-1. Add the behaviour text to the Rust router (M4), with the deterministic summary as the
fallback when no LLM text exists. Write a second blind question set before any more router changes.

### Review findings (orchestrator)

1. The first shell-write live run was not valid: session A ended early because the harness blocks a standalone
   `sleep`, so its claim was released before B wrote. The re-run kept A alive with a different wait command.
2. The daemon had no stop endpoint, so `matricis daemon stop` used a forced kill. A graceful `POST /v0/shutdown`
   was added in review.
3. The hook test with a 150 ms limit failed sometimes under parallel test load. The limit is now 250 ms
   (the hook budget is 300 ms).

### Owner actions

- Run `cargo build --release`, then `target\release\matricis.exe install --dry-run`, then `install`.
- Run `/hooks` in Codex to trust the new hooks. Restart open sessions.
- The week 0 Python hooks stay installed for measurement. The stop rule still applies.

### Known gaps (input for M4)

- Behaviour text is in the Python prototype only, not in the Rust router.
- Codex is not tested live. The Codex shell tool names are a best guess.
- Writes to git-ignored files are not detected.
