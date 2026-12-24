# Milestone M9: lean agent profile, and a watchdog for stuck hooks

Status: DONE 2026-12-05.

## Why

The owner asked why the A/B cost went up and if the router is the wrong direction. The answer from M8 data:

- The route arm adds 297 tokens to the first call of each session (injected route text and the MCP tool entry).
  This is 0.8 % of the context. The total effect over 10 pairs is +0.005 USD. The pair-to-pair noise is
  -0.018 to +0.026 USD. Thus the increase is noise.
- Cost split (prices fitted on the 20 runs): cache write 69 %, cache read 16 %, output 15 %.
- The fixed context is about 35,500 tokens for each API call: 27 tools, 66 skills, 104 slash commands,
  9 agents. Search results (Grep and Read) are about 2,600 tokens for each task.
- The calls before the first edit are 28 % of the tokens. This is the limit for any router. A folder route
  cannot remove these calls in a repo with flat folders.

Conclusion: the fixed context is the large lever, not the route. Decision D-011.

## Lean profile

Flags for `claude -p`:

```
--tools Bash,Edit,Glob,Grep,Read,Write --disable-slash-commands --exclude-dynamic-system-prompt-sections
```

- Fixed context of one call: 30,763 tokens (default) and 8,448 tokens (lean), -72 %.
- `--exclude-dynamic-system-prompt-sections` moves the folder and git status out of the system prompt.
  A second folder then reads 6,254 of 8,448 tokens from the cache.
- The coordination hooks stay active. `--bare` is not used, because it skips the hooks.

## A/B result (run R2, arm off against arm lean)

Same 10 tasks, same hidden tests, same model, one run for each task and arm.

| Measure | Arm off | Arm lean |
|---|---|---|
| Hidden tests pass | 10/10 | 10/10 |
| Module tests pass | 10/10 | 10/10 |
| Correct folder | 9/10 | 9/10 |
| Cost (sum, USD) | 1.49 | 0.91 |
| Tokens (sum) | 2.48 M | 1.21 M |
| Tool calls (sum) | 94 | 96 |

- Cost -39.1 %, tokens -51.0 %, tokens without cache reads -41.9 %. Arm lean cost less in 10 of 10 pairs.
- Arm off in R2 against arm off in R1: cost 1.49 and 1.53 USD. The run-to-run noise is about 3 %.
- Limit: the tasks are small and need no skill, web search or subagent. A task that needs them must not use
  this profile.

## Incident: stuck hook handlers

- From 12:22 to 12:50 local time on 2026-12-05, every `POST /v0/hook` call stayed open. `GET /v0/health`
  still answered in 3 ms. The daemon had 529 threads: the blocking thread pool was full of handlers that
  did not end. The hook client failed open after 300 ms, so no agent was blocked. No event was written.
- All R2 runs fall in this time. The coordination hooks did not work in either arm, so the R2 comparison
  is still fair, but R2 does not test the coordination.
- After a restart, the same hook sequence ends in 2 ms (90 ms for shell tools). The root cause is not known.
- Changes:
  - The daemon records each running hook handler (event name, step, start time; no other data).
  - `GET /v0/health` gives `hooks_in_flight` and `hooks_stuck` (handlers older than 10 s, with the step).
    `status` is `stuck` then.
  - Above 64 running handlers, a new hook gets the reply `none` at once. No new thread starts.
  - The tray restarts the daemon when it sees a stuck handler, at most once in 10 minutes. It adds one
    line to `watchdog.log` with event, step and age. The next incident thus shows the step that hangs.
  - `matricis daemon status` shows a warning for stuck handlers.
  - The hook client logs the Windows read timeout (os error 10060) as `timeout`, not `connection`.

## Follow-up, 8 Dec 2026: dashboard deadlock and dashboard token

- Root cause found for a hang of the same type. `GET /v0/ui/graph` held the engine lock and waited for
  the read_db lock. `GET /v0/ui/metrics` held the read_db lock and waited for the engine lock. The
  dashboard calls the two routes at the same time, so the two handlers can wait for each other for ever.
  After that, each hook waits for the engine lock, and `GET /v0/health` still answers. This is the
  probable cause of the incident of 5 Dec 2026, but there is no log of that time to prove it.
- It was seen live: two dashboard tabs stopped the graph and metrics routes on the real daemon.
- Fix: the two handlers do not hold the two locks at the same time. The test
  `dashboard_graph_and_metrics_in_parallel_do_not_deadlock` sends 200 graph and metrics calls at the same
  time. On the old code it fails after 30 s. On the new code it ends in 0.3 s.
- `matricis install` could not replace a daemon that did not answer but did not exit. Now it stops the
  tray first (its watchdog starts the daemon again), waits for the daemon process to exit, stops it by
  its process id after 5 s, and tries the copy again on Windows error 1224.
- The dashboard showed "The dashboard token is missing" when `/ui` was opened without `#token=...`
  (a bookmark, a new tab, a browser restart). The page now keeps the token in localStorage (D-012) and
  tells the user to run `matricis ui` when the token is missing or not valid.
- Later the same day the owner still saw no dashboard: a browser profile that never opened `matricis ui`
  has no stored token. Now the daemon puts the token in the page when the user opens `/ui` directly
  (D-013). Live check: storage cleared, `http://127.0.0.1:47700/ui` and `http://localhost:47700/ui`
  both show "Connected" with no token in the URL.
