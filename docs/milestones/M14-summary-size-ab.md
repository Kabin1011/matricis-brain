# M14: A/B test of an earlier summary of a long session

Status: DONE 2026-12-30 (run L1). Stage 1 is NOT VALID by its own rule, and it shows no saving. The sections "Question" to
"Limits that are known now" were fixed before the first run and did not change.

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

## Result of stage 1

6 pairs, 16.96 USD at API prices for all sessions. The recalculation cost 0.25 USD more.

| Measure | A: present setting | B: summary near 167,000 |
|---|---|---|
| Cost of the next works | 4.79 USD | 5.28 USD: +10.1 % (95 % interval -2.9 to +24.0) |
| Session S1 | 2.53 USD | 3.05 USD: +20.7 % |
| Session S2 | 2.26 USD | 2.22 USD: -1.7 % |
| Works that pass the hidden tests and the module tests | 6 of 6 | 6 of 6 |
| Decisions kept | 20 of 22 | 19 of 22 |
| Model calls | 33 | 43 |
| Summaries | 0 | 3 |

- **Not valid:** arm B of S1 had two summaries, and the rule permits one. Three works filled the prompt again.
- **Growth:** the program gives a median of -37,293 tokens, but the second summary made the last prompt of S1 small. Without that
  error the median is about +23,700 tokens, above the limit of 20,000. This correction came after the run.
- **Summaries:** the three cost 0.45 USD, which is 93 % of the difference between the arms.
- **Quality:** no loss is visible. Both arms gave both facts correctly. Each lost decision is the rule about `test`.

## Checks

- A separate Opus 5.6 session calculated the result again from the rows. It got the same costs, and it also says "not valid".
- For the 32 steps without a summary, the billed cost and the cost from the transcripts agree to 0.00001 USD.
- The field `out` in the rows is too low, because the stream does not give the final output tokens. The costs do not use it.

## What it changes in M13

M13 used 4,682 tokens of extra reading after a summary. In this test it was about 22,000 tokens, and 4 more calls. The table has the replay
of the 30 days of logs with these values. The extra calls count as 20,000 more tokens.

| Summary near 167,000 tokens | All sessions | Without the 2 largest |
|---|---|---|
| Extra reading of M13 | -17.9 % (-21.6 to -8.0) | -10.4 % (-14.5 to -5.0) |
| Extra reading of this test | -11.8 % (-15.3 to -2.1) | -4.6 % (-8.7 to +0.9) |
| Extra reading and extra calls of this test | -8.3 % (-11.9 to +1.9) | -0.7 % (-5.1 to +5.2) |

So the saving is not proven. If it is real, most of it comes from two very long sessions.

## Why the test does not decide the question

A real session has a median of 196 calls between two summaries. This test had 16 to 22 calls in each arm, and the prompt grew by about
8,000 tokens for each call, against 1,149 in the logs. So arm B had little time to earn back its summaries.
A test with the correct length needs about 200 calls in each arm, so some hundred USD for a clear answer.

## Recommendation

Do not change the setting. Do not start stage 2 with this design.
