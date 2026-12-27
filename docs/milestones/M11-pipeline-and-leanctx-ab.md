# Milestone M11: A/B test of a pipeline of sessions, with and without LeanCTX

Status: DONE 2026-12-26. Decision of the owner: open. This document has the measurement only.

## Question

Can a pipeline of new sessions (plan, build, review, fix), together with LeanCTX, do a task for a lower cost than one
session? The pipelines of 1DevTool and the old pipeline of Matricis (D-024) work in this way.

## Method

| Item | Value |
|---|---|
| Runner | `bench/ab/pipe.py` |
| Model | Sonnet in all roles, Claude Code with `claude -p`, lean profile (M9) |
| Small tasks | The tasks of M10. 5 of 8 are complete in all arms: T01, T04, T07, T11, T12 |
| Real task | The task of the cost test in I4 (run B2) |
| Repetitions | 1 for each task and arm |
| LeanCTX | 3.12.29, from a private folder, telemetry off, not installed |

| Arm | What it does |
|---|---|
| `single` | One session does the full task |
| `single-gov` | The same, with the LeanCTX hooks that `lean-ctx init --agent claude` installs |
| `pipe` | Four roles in new sessions. Each role gets the text of the role before it |
| `pipe-gov` | `pipe` with the LeanCTX hooks |
| `pipe-hyb` | `pipe` with the `ctx_*` tools of LeanCTX. Its session memory goes from role to role |

## Result

Costs are at API prices, in USD.

| Arm | 5 small tasks | Against `single` [95 % interval] | Real task |
|---|---|---|---|
| `single` | 1.40 | | 1.01 |
| `single-gov` | 1.25 | -10.9 % [-14.9, -6.2] | 0.86 |
| `pipe` | 3.92 | +180.0 % [+153.4, +210.1] | 1.98 |
| `pipe-gov` | 3.28 | +133.9 % [+104.5, +174.0] | not complete |
| `pipe-hyb` | 3.47 | +147.6 % [+113.4, +182.4] | 1.92 |

- All small runs passed the hidden tests. On the real task, one test failed in all arms, and it fails on the base commit
  too. A reading of the four diffs found the four requirements met in each. No check ran the SQL of the real task.
- The pipeline wrote 3.2 times as many cache tokens as one session on the small tasks (637,831 against 201,847).
- The plan role alone cost 0.24 USD for a small task. The full single session cost 0.28 USD.

## Why

The old pipeline shows the same cause. In its 71 stored calls (49.11 USD), 73 % of the cost is cache writes, 5 % is cache
reads and 22 % is output. A new session cannot use the context of the session before it, so it pays the full price for
the same code again. LeanCTX makes the text smaller, but it does not remove the new read. In a sandbox, a new session
got the same 175,153 characters for the same 12 files as the first session.

## Limits

- One repetition, one repository, one model. The same arm on the same task changed by up to 50 % between two runs.
- In an earlier run of T01 (S1), `single-gov` cost 11.7 % more than `single`. So the gain of the LeanCTX hooks is not proven.
- All arms passed, so these tasks cannot show a gain in quality from the review role.
- The computer was near its memory limit. Do not compare the times.
- The first run of the real task (B1) is not used: Node 26 breaks 71 tests of the repository without
  `NODE_OPTIONS=--no-experimental-webstorage`. Run B2 has this option in all arms.
- The runner counted the tokens of the last part only when a session had a background command. This is repaired after the
  run. The costs were always correct.

## Sessions without a window

This is a separate question from the cost. On Linux, with Claude Code 2.1.358 and a stand-in model, `claude --bg` started a
session without a window. Hooks of the same kind as in D-051 answered a question, approved the plan, permitted `git push`,
and started a new turn after the report. This was not tried on Windows, with a real model, or with `matricis-hook`.
