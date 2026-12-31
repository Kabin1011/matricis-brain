# Milestone M12: Replay of a hook that makes command output short

Status: DONE 2026-12-30. Decision: do not run the A/B test and do not install the hook.

## Question

Can a hook that shortens the output of tests, builds and `git diff` make a Matricis task at least 8 % cheaper? The value of
8 % is the stop rule of the A/B test. It was fixed before the measurement.

## Method

| Item | Value |
|---|---|
| Hook | `bench/ab/shorten.py`. It keeps the lines about faults, the start and the end of a test output. It keeps each changed line of a diff. The full output goes to a file |
| Replay | `bench/ab/audit.py --days 30`. It applies the hook to the outputs in the local logs, and calculates the cost of the removed text. It uses no model |
| Prices | API prices of 30 December 2026 |

## Result

| Sessions | Number | Cost in USD | Most that the hook saves |
|---|---|---|---|
| Task sessions | 22 | 44.91 | 4.3 % (tests 3.5 %, diffs 0.8 %) |
| Separate checks | 52 | 26.24 | 3.8 % (tests 2.1 %, diffs 1.7 %) |
| Task conversations | 4 | 1.89 | 0 % |
| Normal sessions | 129 | 831.02 | 1.2 % |

The highest possible saving is below 8 %, so an A/B test for 12 to 15 USD cannot pass the rule.

## Limits

- The replay does not include the cost when the agent opens the full output again. The real saving is thus smaller.
- The replay cannot show a change in the behavior of the agent.
- All output of tests, builds and diffs is 19.2 % of the cost of a task. A hook that saves 8 % must also remove changed lines
  or faults. This was not tried, because the agent needs these lines.
- Claude Code cannot change the output of a command that failed. In the logs, this is 0.1 % of the cost or less.
