# Milestone M4: router quality in Rust, and Codex

Status: DONE 2026-12-04, except the live Codex test (it waits for the owner install, see below).

## Goal

1. Put the behaviour text of M3-3 into the Rust router, with the deterministic summary as the fallback.
2. Check the M3-3 result on a second blind question set, to control overfit.
3. Test Codex live against the daemon.

## Deliverables

| ID | Deliverable | Path | Owner |
|---|---|---|---|
| M4-1 | Migration 0002 (`unit_behaviour`, FTS5 column `behaviour`), weights path 3, summary 1, behaviour 1, `matricis summarize` and `matricis import-behaviour` | `crates/matricis-core/`, `crates/matricis-cli/` | Codex worker |
| M4-2 | Second blind set: 8 INDIRECT and 8 CROSS_REPO questions, frozen (sha256 in the private data folder) | private | Opus subagent (no access to router code or scores) |
| M4-3 | Review, end-to-end evaluation through the daemon, this document | `docs/milestones/` | Opus (orchestrator) |

## Result

### Tests

| Check | Result |
|---|---|
| `cargo test --workspace` | 148 pass, 0 fail |
| `cargo clippy --workspace --all-targets -- -D warnings` | clean |
| Python: spec 22, router 33 | all pass |

### Router, both blind sets (k = 5, 5 repos, 61 units, scope all)

| Router | Set 1 @1 / @5 (n=14) | Set 2 @1 / @5 (n=16) | Both @5 (n=30) |
|---|---|---|---|
| Baseline (BM25 over file paths) | 0.14 / 0.57 | 0.00 / 0.19 | 0.37 |
| FTS5, deterministic summary | 0.36 / 0.64 | 0.19 / 0.56 | 0.60 |
| FTS5 + behaviour text (Python prototype) | 0.71 / 0.79 | 0.31 / 0.75 | 0.77 |
| FTS5 + behaviour text (Rust daemon, end to end) | 0.71 / 0.79 | 0.31 / 0.75 | 0.77 |

- Set 2 was written after M3-3 by a subagent that did not see the router code, the summaries or any score.
  Each variant ran once on set 2. No weight was changed.
- The Rust daemon gives the same numbers as the Python prototype on both sets. The behaviour text was imported
  from the prototype cache (61 rows); `matricis summarize --dry-run` then reported 0 units that need new text,
  so the source hashes of Rust and Python agree.
- recall@5 0.77 over 30 questions against the threshold 0.80: NOT MET, but close. Gain over the baseline at @5:
  +0.40 (threshold +0.10): met.
- recall@1 on set 2 (0.31) is much lower than on set 1 (0.71). The first unit is often wrong; the correct unit
  is usually in the top 5. This agrees with D-001: Matricis returns 3 to 5 candidates, and the provider reads the code.

### Decision

Keep the router with behaviour text in MVP-1. Do not tune more on these two sets. The next router data comes
from real use (route calls and the units that the session then reads), not from more synthetic questions.

### Live Codex test: blocked

The test needs Codex to run the Matricis hooks. Codex runs only hooks that the owner trusted with `/hooks`.
The auto mode classifier refused the one-run bypass flag (`--dangerously-bypass-hook-trust`), and this was
not worked around. After the owner runs `matricis install` and trusts the hooks in Codex, the orchestrator runs
the cross-tool test: a Claude Code session claims a file, and a Codex `apply_patch` on that file must be denied.

### Review findings (orchestrator)

- The Codex worker could not run the Python tests in its sandbox. The orchestrator ran them: all pass.
- No defect found in the Rust port. The end-to-end numbers are identical to the prototype.

### Owner actions

1. `cargo build --release`, then `target\release\matricis.exe install` (see M3).
2. `/hooks` in Codex, trust the Matricis hooks. Restart open sessions.
3. Optional, once: `matricis import-behaviour %USERPROFILE%\.matricis\proto\llm-summaries.jsonl` and
   `matricis index <repo paths>` to reuse the 61 summaries that were already paid for.
