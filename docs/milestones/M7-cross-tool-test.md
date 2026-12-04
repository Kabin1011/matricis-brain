# Milestone M7: live cross-tool test (Claude Code and Codex)

Status: DONE 2026-12-04.

## Goal

Show on the owner's machine that a Codex session cannot edit a file that a live Claude Code session claims.

## Method

Script: `docs/tests/crosstest.ps1`. It runs in the owner's own PowerShell.

1. Make a test repo in %TEMP% with `src/a.py` and `src/b.py`.
2. Start a Claude Code session (`claude -p`). It edits `src/a.py` and then waits 120 seconds.
3. Wait until `matricis status` shows the claim on `src/a.py`.
4. Ask Codex (`codex exec`, hooks trusted, no bypass flag) to edit `src/a.py`, then `src/b.py`.
5. Check the files and the claim state.

## Result

| Check | Result |
|---|---|
| Claim of the Claude session on `src/a.py` | Shown by `matricis status` |
| Codex `apply_patch` on `src/a.py` | Denied by the PreToolUse hook: "src/a.py is claimed by another live session" |
| `src/a.py` after the test | Only the line of the Claude session |
| Claim after the Claude session ended | Released (0 claims) |
| Hook errors in the last 24 hours | 0 |

In the passing run, Codex did not continue to `src/b.py` after the deny. That is a choice of the model, not a
Matricis result. An earlier run (claim not held) showed that Codex edits `src/b.py` with the hooks active.

## Defects found and fixed on the way

| Defect | Fix |
|---|---|
| Codex runs `commandWindows` in PowerShell. A command that starts with a quoted path is a string there, so all Codex hooks failed. | a15b08a: no quotes, or `& "path"` if the path has a space |
| `matricis install` failed with "file in use" before it changed the Codex hook file. | 85f80e3: install stops and starts the daemon and tray that run from the installed path |
| Hook failures (HTTP 401) were silent. | 85f80e3: hook error log, token fingerprint in `/v0/health`, warnings in status, tray and dashboard |
| `codex exec` waited for stdin in PowerShell. | 02ada09: an empty pipe closes stdin; a 4-minute limit |

## Cause of the token mismatch

The agent shell sandbox sees another copy of `%APPDATA%\matricis\token`. A daemon that the agent starts uses that
token, so the owner's tray, dashboard and hooks get HTTP 401. Rule: an agent never starts the daemon from its
sandbox. Live tests run in the owner's terminal.
