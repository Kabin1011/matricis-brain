# Milestone M10: A/B test of CodeGraph with the lean profile

Status: DONE 2026-12-22. Decision: do not give CodeGraph to agents by default.

## Question

Does CodeGraph (a local symbol graph with an MCP server) lower the cost of an agent that already uses
the lean profile (M9)?

The stop rule was fixed before the run. Give `codegraph_explore` to agents by default only if:

- the cost is at least 10 % lower in the set "all", and
- arm leancg has no more hidden test failures than arm lean.

## Method

| Item | Value |
|---|---|
| Arms | `lean` (M9 profile) and `leancg` (the same profile and the CodeGraph 1.6.7 MCP server) |
| Tasks | 15 real tasks on one private TypeScript repository: 10 small tasks (from M8) and 5 new "callers" tasks |
| Runs | 3 for each task and arm: 90 agent runs, the same model in both arms |
| Index | 1,117 files, 49,891 nodes, 143,619 edges |
| Commands | `ab.py run --run C1 --arms lean,leancg --reps 3`, then `ab.py compare --run C1 --arms lean,leancg` |

- A "callers" task changes the signature or the return contract of a function. Its callers are in 5 to 7
  other files. The prompt names the function and the behaviour. It does not list or count the callers.
- The list of files that must change comes from grep and the TypeScript compiler, not from CodeGraph.
  Grep found one caller (a dynamic import) that a scan of direct calls did not find.
- Each new hidden test fails on the base commit, passes on a reference solution, and fails when only the
  definition changes.
- The task file and the hidden tests were frozen with sha256 before the first agent run. The hashes were
  the same after the last run.
- The prompt does not tell the agent to use CodeGraph.
- The arm order changes between tasks and repetitions.

### Runner changes

- One index build took 163 to 209 s. All worktrees have the same commit, so the runner now builds one index
  and copies it (0.8 s). It also restores the file times, because CodeGraph gives less detail when they
  are different. Seven queries gave the same output on a new index and on a copy.
- The `node_modules` folder of the target checkout belonged to a different branch, and some module tests
  failed for that reason. The task bank can now set a dependency folder that matches the base commit.
- `validate` accepts `--tasks`, so parts can run at the same time.

## Result

| Measure | lean | leancg |
|---|---|---|
| Runs | 45 | 45 |
| Hidden test failures | 0 | 0 |
| Module test failures | 0 | 0 |
| Missed caller files | 0 | 0 |
| Cost (sum, USD) | 5.85 | 7.45 |
| Runs that called CodeGraph | - | 36 of 45 |
| Mean result size of one CodeGraph call | - | 23,973 characters |
| Mean cache read tokens for each run | 162,183 | 216,739 |
| Mean cache write tokens for each run | 18,073 | 25,819 |
| Mean output tokens for each run | 4,137 | 4,049 |

Saving of leancg against lean. A negative value means that leancg uses more. The interval is a 95 %
bootstrap interval with the tasks as samples.

| Measure | all (15) | small (10) | callers (5) |
|---|---|---|---|
| Cost | -27.3 % [-37.3, -18.4] | -33.3 % [-49.0, -19.8] | -21.7 % [-30.7, -9.7] |
| Tokens | -33.7 % [-47.4, -21.5] | -34.6 % [-59.1, -15.3] | -33.0 % [-46.3, -18.3] |
| Tokens without cache reads | -34.4 % [-46.0, -24.4] | -42.6 % [-59.6, -27.8] | -25.7 % [-34.2, -13.5] |
| Tool calls | 6.0 % [-1.5, 14.4] | 10.1 % [-3.2, 22.0] | 2.7 % [-4.4, 12.2] |
| Tool calls before the first edit | 18.0 % [4.1, 32.7] | 23.0 % [3.2, 43.3] | 9.7 % [-7.1, 23.7] |
| Duration | -3.4 % [-10.5, 3.2] | -2.3 % [-13.4, 7.2] | -4.5 % [-13.3, 2.9] |

- The stop rule gives FAIL. The cost is higher, and the interval does not include zero.
- leancg cost less in 1 of 15 tasks, by 0.2 %.
- No run was excluded. All 90 runs ended with success. No CodeGraph call was empty, denied or in error.

## Why the cost is higher

- One CodeGraph call returns about 24,000 characters. The agent keeps this text in its context, so each
  later API call reads it again. The agent makes only 6 % fewer tool calls, which does not pay for it.
- The 36 runs that called the tool cost 30.6 % more than the lean mean of the same tasks. The 9 runs that
  did not call it cost 6.0 % more. The probable cause is the tool description, which is in each request,
  but 9 runs are too few to prove it.
- The prompt cache is not the cause. The first API call read a warm cache in all 90 runs:

| First API call | lean | leancg |
|---|---|---|
| Cache read tokens (the same in each run of the arm) | 6,173 | 6,871 |
| Cache write tokens (mean) | 7,603 | 9,093 |

## Limits

- One repository, one model and one CodeGraph version with its default output size.
- Arm lean found all callers in all runs. Thus these tasks cannot show a quality gain from CodeGraph. The
  prompts name the function, and its name is easy to find with grep. Changes with indirect calls, common
  names or more than one repository are not tested.
- The tasks are short (about 8 API calls). A long session can have a different result.
- Both arms had denied shell commands (53 in lean, 52 in leancg), for example inline scripts and the type
  checker. The allow list is the same in both arms.
- The index time (up to 209 s) is not in the cost.
- With 5 tasks, the interval of the "callers" set is less reliable than the interval of the set "all".

## Decision

Do not add CodeGraph to the default agent profile. The lean profile (D-011) stays the default. This test
does not measure CodeGraph as a tool for a person, or for a review step.
