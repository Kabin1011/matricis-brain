# I4: One session for each task

Date: 25 December 2026. Decision: D-042. Code: `proto/intake/rpi.py`, `agents.py` (`turn`) and `claude_cli.py`.

## Flow

1. "Plan" starts a session in a folder of its own. The session reads the code and returns a short plan.
2. The owner answers the questions. Each answer goes to the same session, which does not read the code again.
3. "Approve plan and build" gives the session the permission to change files. The program runs the checks. It gives the
   checks that fail back to the session, two times at most, and makes the commit.
4. The owner reads the result and approves the push.

The session uses the same tools, schema and system prompt in all turns, because a change makes its prompt cache useless.
Only the permission to change files is different, and this does not change the cache.

## Limit

`limit_usd` in `bot.json` is the limit of a task for the plan, the answers and the build together. It is in USD at API
prices and not in tokens, because a token from the cache costs 20 times less than a new one. At the limit the bot shows the
cost, and "Continue" permits the same amount again. The step `intake` and the translation are not in the limit.

## Cost of an answer that comes late

The cache lives for 5 minutes. After that, the first call writes the full context again. These are the published prices of
Opus 5.6, and not a measurement:

| Context of the session | One cold start |
|---|---|
| 40 000 tokens | 0.20 USD |
| 80 000 tokens | 0.40 USD |
| 100 000 tokens | 0.50 USD |

In the old flow, a new plan after an answer cost 3.00 to 4.34 USD (T-0017). A cache of one hour costs 60 % more for each
write, and an answer often comes later than one hour, so the bot selects 5 minutes. Send all answers of a task together:
each send can cost one cold start.

## Not proven

- No real session went through this flow. The tests use a stand-in for Claude Code. A trial must show that Claude Code
  refuses a change before the approval, stops at the limit, and continues the session after both.
- The goal is "less than one normal session". Only the same task in both ways can show that.
- The step `intake` reads the code before the session starts, and also after each correction of a draft. This cost stays.

## Limits

- The session belongs to one model of Claude. Without quota for it, the task waits. Codex does not take over.
- After a timeout of a turn (30 minutes), the cost of that turn is not known, so it is not in the sum.
- Claude Code before version 2.1.277 counts the cost of each call from zero. The sum can then be too low.
- Claude Code removes old sessions. The bot then starts a new session from the plan, and the cost still counts.
- A plan of an older version has no session. Its build starts one with the plan and its research.
