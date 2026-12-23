# Milestone M5: dashboard, tray icon and PATH

Status: DONE 2026-12-04.

## Goal

Make the state of Matricis visible without a terminal, and make the benchmark data easy to check.
Keep it light: no Electron, no external network requests, no new runtime.

## Deliverables

| ID | Deliverable | Path | Owner |
|---|---|---|---|
| M5-A | Dashboard served by the daemon: `GET /ui` (static page in the binary), `GET /v0/ui/graph`, `GET /v0/ui/metrics`; hook handling time (`dur_us`) in the event log | `crates/matricisd/` | Codex worker |
| M5-B | `matricis ui`, tray icon (`matricis-tray`), installer copies the tray and adds the bin folder to the user PATH | `crates/matricis-cli/`, `crates/matricis-tray/` | Codex worker |
| M5-C | Review in a browser, UI defect list, this document | `docs/milestones/` | Opus (orchestrator) |

## Design

- The page is one HTML file with inline JavaScript, embedded with `include_str!`. The graph is a force layout on a
  canvas, written for this project. There is no CDN and no external request.
- The token is in the URL fragment (`/ui#token=...`). The browser does not send the fragment to the server. The page
  moves it to localStorage and removes it from the address bar. Thus a bookmark, a new tab or a browser restart opens
  `/ui` without the fragment (D-012). On a 401 the page removes the stored token and tells the user to run `matricis ui`.
- `/v0/ui/*` needs the bearer token. These routes accept an Origin header only from `http://127.0.0.1:<port>` or
  `http://localhost:<port>`, and they check the Host header (defence against DNS rebinding). All other routes still
  refuse any Origin header.
- `/ui` sends a Content-Security-Policy, `X-Frame-Options: DENY` and `Cache-Control: no-store`.
- The graph contains session keys, relative paths, tool names and states only. No prompt text, file content or commands.
- Router evaluation rows come from `<config dir>\bench\router-eval.json` (numbers only).

## Result

| Check | Result |
|---|---|
| `cargo test --workspace` | 153 pass, 0 fail |
| `cargo clippy --workspace --all-targets -- -D warnings` | clean |
| Daemon hook handling time (sample events, release) | p50 85 us, p95 317 us (server side only) |
| External URLs in the page | none (only the SVG namespace string) |

### Review findings (orchestrator)

The first version passed all tests but was not usable. Review in a browser found:

1. The graph put all nodes on one line when there were fewer than 20 nodes (initial positions had the same y).
2. Labels showed only on hover. The latency chart was empty with one data point. The events chart was one line
   for all kinds.
3. The router table used `innerHTML` with values from a file (XSS risk, low because the file is local).
4. The browser showed an old copy of the page after an update (no cache header).

Codex fixed 1 to 3 (force layout with cooling, labels, Fit button, node details, charts with axes and legends,
DOM text only). The orchestrator added `Cache-Control: no-store` for 4.

Lesson: tests do not catch visual defects. A UI change needs a check in a browser before it is called done.

## Owner actions

1. Stop the daemon first, because Windows does not let the installer replace a running program:
   `%LOCALAPPDATA%\matricis\bin\matricis.exe daemon stop`.
2. `target\release\matricis.exe install`. This copies the tray program, updates the Startup entry and adds the bin
   folder to the user PATH. Open a new terminal after it.
3. `matricis ui` opens the dashboard. `matricis-tray` shows the tray icon (it also starts at logon).

## Known gaps

- The tray icon was built and unit-tested, but it was not checked by hand on the desktop.
- Latency is the server-side handling time. The full hook time (process start and HTTP) is measured only by the
  release latency test of the hook client.
- The Claude Code against Codex live test still waits for the owner to trust the hooks in Codex (`/hooks`).
