# Milestone M3: daily use on the owner's machine

Status: IN PROGRESS. Started 2026-12-04.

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
