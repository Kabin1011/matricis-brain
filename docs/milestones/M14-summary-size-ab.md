# M14: A/B test of an earlier summary of a long session

Status: the rule is fixed on 2026-12-30, before the first run. No result yet.

## Question

Does a summary at a smaller size make the next works of a long session cheaper, with the same quality?
M13 calculated a saving from logs. It cannot show the quality, or how the agent works after an earlier summary.

## Method

| Item | Value |
|---|---|
| Runner | `bench/ab/long.py run --run L1` |
| Model | Opus 5.6, effort medium |
| Works | The task bank of M10: 10 small tasks and 5 callers tasks, with hidden tests |
| Place | A clone without a remote. The target repository does not change |
| Long session | One session does the works one after the other, until its prompt is 175,000 tokens or more |
| Copy | `--fork-session`. Both arms start with the same history and the same files, in the same folder |
| Arm A | `--autocompact auto`. The summary comes near 367,000 tokens, so this arm keeps the full history |
| Arm B | `--autocompact 200k`. The summary comes near 167,000 tokens, so it comes at the start |
| Next works | 3 callers tasks, one after the other, in each arm |
| Stage 1 | 2 long sessions, so 6 pairs. Session S1 runs A first, and S2 runs B first |
| Limit | No new step starts after 32 USD at API prices |

In the first part, the person gives three rules (a line in a log file, `test` and not `it`, a tag in a comment) and two facts
(a retry limit, a release name with a date). The program looks for the rules in the change of each next work.
It asks for the facts at the end of each arm.

## Rule after stage 1

The test is valid only if each arm B has one summary and each arm A has none.
The test stops if one of these is true:

1. Two or more works pass the hidden tests and the module tests in arm A but not in arm B.
2. Arm B keeps two or more decisions fewer than arm A. There are 22 for each arm: 3 rules in 6 works, and 2 facts in 2 sessions.
3. The prompt of arm B grows by 20,000 tokens or more above arm A, over the three works (median).

If the test does not stop, the owner decides about stage 2 (15 pairs in total). Stage 1 alone is not a proof of the saving,
because 6 pairs give a wide interval.

## Limits that are known now

- The summary costs about 0.3 USD. Three works are fewer than the usual number of works between two summaries, so arm B
  looks worse here than in a real long session.
- The sessions have a small start, with no connectors, skills or memory. The start of a real session is larger.
- The tasks are small. All arms passed them in M10, so only a large loss of quality is visible.
