# M13: Cost of normal Claude Code sessions

Date: 2026-12-30. Status: calculated from logs. No A/B test. No setting is changed.

## Question

Matricis tasks and checks have about 8 % of the cost. Where does the cost of the normal sessions go?

## Method

`bench/ab/normal.py` reads the local logs of 30 days. It calls no model. It prints sums only.
It calculates the cost of the recorded calls again with a summary of the history at a different size.
The size after a summary and the extra reading come from 45 real summaries in the logs.

## Result

131 sessions, 10,366 calls, 834 USD at API prices.

- Two Stride sessions of 7 to 8 days have 54 % of the cost.
- Calls with a prompt above 200,000 tokens have 53.5 % of the cost.
- A real summary makes the prompt smaller, from 365,616 to 79,402 tokens (medians).
- In the next 20 calls the prompt grows by 4,682 tokens more than usual (median of 41).

| Setting | All sessions, 95 % interval | Without the 2 largest sessions |
|---|---|---|
| Summary at 100,000 tokens | +0.2 % (-6.4 to +19.1) | +14.3 % (+6.9 to +24.6) |
| Summary at 150,000 tokens | -17.6 % (-21.4 to -7.2) | -10.0 % (-14.3 to -4.0) |
| Summary at 200,000 tokens | -15.6 % (-18.6 to -7.3) | -9.7 % (-13.5 to -4.5) |
| Summary at 300,000 tokens | -8.6 % (-10.7 to -2.9) | -4.7 % (-7.4 to -1.3) |
| Summary at 200,000 tokens, and before a wait of 1 hour above 100,000 | -18.3 % (-21.9 to -8.8) | -11.3 % (-15.4 to -6.2) |

## Limits

- The agent can make different calls after an earlier summary. The calculation does not know them.
- If the agent reads 20,000 tokens again after each summary, the saving at 200,000 tokens is 10.5 %. With 50,000 tokens it is about zero.
- The calculation says nothing about the quality of the work.
- Two sessions have a large effect on the numbers.

## Decision

Claude Code already has the settings `autoCompactWindow` and `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS`.
So Matricis gets no new code. An A/B test of the setting comes first, and the owner decides about it.

## Later result

M14 found more extra reading after a summary than the logs show. With its values the saving is 8 % to 12 % for all sessions, and 1 % to 5 %
without the two largest sessions. The interval then includes zero in most cases. Do not use the table above as a proof.
