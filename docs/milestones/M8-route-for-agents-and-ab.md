# Milestone M8: agents use the router, and the first A/B test

Status: DONE 2026-12-05.

## What was built

| Part | Result |
|---|---|
| `matricis mcp` | stdio MCP server with one tool, `matricis_route`. Compact text result. A daemon error gives a tool error. |
| Route injection | At UserPromptSubmit the daemon adds the top 3 folders for the prompt. Turn it on with `MATRICIS_ROUTE_INJECT=1` or `route_inject = true`. The prompt is never stored. Route time in live sessions: about 1.7 ms. |
| `POST /v0/route` with `cwd` | A worktree maps to the repo id of its main repo. |
| `matricis summarize` on Windows | Finds `claude.cmd` in PATH. Before, every LLM call failed to start and the command made no behaviour text. |
| A/B runner `bench/ab/ab.py` | One worktree for each task and arm, `claude -p` with stream-json, hidden acceptance test. Parallel mode for overlap data. |

## A/B method

- Target repo: a private TypeScript web app of the owner. 28 index units, with LLM behaviour text.
- 10 small tasks. The task text describes the behaviour and does not name the file. Each task has a hidden
  vitest test. All 10 hidden tests fail on the base commit. Task text and tests stay in `%USERPROFILE%\.matricis\ab`.
- Agent: `claude -p --model sonnet`, the same tools in both arms, `--strict-mcp-config`.
- Arm off: no MCP server, `MATRICIS_ROUTE_INJECT=0`. Arm on: `matricis mcp` and `MATRICIS_ROUTE_INJECT=1`.
- One run for each task and arm (10 pairs). The coordination hooks were active in both arms.

## A/B result

| Measure | Arm off | Arm on |
|---|---|---|
| Hidden tests pass | 10/10 | 10/10 |
| Module tests pass | 10/10 | 10/10 |
| Tool calls before first edit (sum) | 46 | 46 |
| Cost (sum, USD) | 1.53 | 1.54 |

- Saving: total tokens 2.9 %, tokens without cache reads -0.8 %, cost -0.4 %. Arm on cost less in 5 of 10 pairs.
- The decision threshold (20 % saving) is not met. With n = 10 and one run each, the result is "no measurable effect".
- The agent called `matricis_route` once in 10 runs, with empty input. Claude Code defers MCP tool schemas,
  so the agent did not see the input schema. The MCP tool is thus almost unused without a prompt rule.
- Cause: the baseline agent already finds the file in 2 to 9 tool calls. The target repo has flat folders
  (one server folder has more than 100 files), so a folder-level route adds little. For some tasks the first
  route result is a documentation folder.

## Parallel test (3 sessions on the target repo, arm on)

| Session | Brief | Result |
|---|---|---|
| W1 | Contract tests for one service adapter | Done, no overlap |
| W2 | Replay tests and a timeout setting for a second adapter | Done, edited the shared configuration file and the adapter file |
| W3 | One shared outbound timeout | Partly done: 5 edits on the same two files denied, the agent stopped and reported it |

- The overlap was induced: the briefs W2 and W3 both ask for a timeout in the same code. It shows the mechanism,
  not the natural incident rate.
- The deny prevented a text conflict. It did not prevent a semantic duplicate: W2 and W3 each added their own
  timeout setting. A person or a planner must still merge the intent.
- All three patches apply on the base commit together (with whitespace ignored).

## Week 0 data on 2026-12-05

- 1.7 days of data (the stop rule needs 7). 0 confirmed incidents.
- 68 candidates. 65 come from test repos in temporary folders or A/B worktrees. 3 are low confidence.

## Decision input for 2026-12-17

- Token saving: not shown (-0.4 % cost, n = 10).
- Natural incidents: 0 so far. The induced test shows that the deny works.
- If the natural incident rate stays below 1 each week, the rule in the plan says: stop daemon work and move to
  the PM-agent pipeline.
