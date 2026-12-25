# How Matricis can know the state of a task

Status: the owner selected this proposal on 25 Dec 2026 (D-052). `proto/intake/verify.py` has it.

## Problem

T-0003 ended without a change of code. The agent said correctly who must act next, but only in the text of its report.
Matricis had no field for this. It started no separate check, and it offered "Push" without a commit. PR 27 repaired the button only.

## What other work shows

- OpenAI Symphony: "treating agents as rigid nodes in a state machine doesn't work well". The agent writes to the ticket itself. Some
  tickets are only an investigation. <https://openai.com/index/open-source-codex-orchestration-symphony>
- An agent often changes code when no change is necessary. A prompt that permits "no change" increased the correct result from 65 % to
  80.5 % (Sonnet 4.6) and from 60.5 % to 88.5 % (GPT-5.4 mini). But the agents then also stopped more often when a change was
  necessary. <https://arxiv.org/abs/2605.07769>
- A model that reads the words of an agent is a weak judge of a false "done": AUROC 0.65 or less. Small text classifiers were better
  (0.83 and 0.95), but they need examples from the same type of work. <https://arxiv.org/abs/2606.09863>
- `/goal` of Claude Code uses a small model after each turn. This model calls no tools, so it sees only what the agent wrote.
  <https://code.claude.com/docs/en/goal.md>

## Trial

`tools/record_trial.py`, on the laptop of the owner, Claude Code 2.1.358, Sonnet. 6 small made-up cases: a code fault, no quota, already
correct, code and a migration, an old quota error that hides a code fault, and two requests that disagree. The new rule had two runs
for each case, the present rule one. All 22 jobs ended, for 3.27 USD at API prices.

| Question | Result |
|---|---|
| Does the agent write its record? | 12 of 12, with a correct folder and commit |
| Does it change code only when this is right? | New rule 12 of 12. Present rule 5 of 6: it selected a side when two persons disagreed |
| Does "waits for a person" divide finished tasks from blocked ones? | No. The list was never empty, also when only the deploy was open: 6 of 12 correct |
| Does a small model (Haiku) know it from the report? | No. It said "waits" in 17 of 18 runs: 10 of 18 correct |
| Does the agent make a task list with the tools of Claude Code? | No. 0 of 18 runs |
| Can a second session find a false "not the code"? | 4 of 4 correct: 2 true and 2 false claims. 0.12 to 0.23 USD and 14 to 20 s each |
| Cost of a run | New rule 0.155 USD, present rule 0.132 USD |

Limits: the cases are small, the numbers are small, and the sessions had no approval of a plan. The labels are ours.

## Proposal

No list of results, and no model that guesses. Each part comes from the one who can know it:

| Part | Source |
|---|---|
| Where the task is, and who must do what next | The agent, in its own words, in a record that it writes before each end of a turn |
| Works, stopped, asks | The hooks, as now |
| "Push" | Git: there is a commit that no remote has |
| Approval of the plan, push, production, "Done" | The owner |

- The line of a task is: "Ready to push" if there is a commit to push. If not, it is the first open action of the record.
  In the 12 records of the trial, this gives a correct next step each time. This is our judgement after the runs.
- The full list is always beside "Push". A task can need both a push and a migration, so "code changed" and "outside the code" must not
  be two different results. This is the difference from the draft with three results.
- A record without a commit starts the separate check. It tries to prove that the conclusion is wrong.
- "Check again" wakes the same session after the owner did the action. The session looks at the field `seen` of the action, and
  continues. Matricis does not run a command from the record itself, because an agent wrote it.
- Not in the proposal: a check by time, a classifier, and new tasks that an agent makes. Add one only when a real task needs it.

The hard rules that stay are gates, not stages: the approval of the plan, no push and no production without the owner.
