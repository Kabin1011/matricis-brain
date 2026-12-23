# Matricis Brain

Matricis gives parallel Claude Code and Codex sessions on one Windows machine a shared view:
which session works on which files and intent, and which subfolder of a repo is relevant to a task.

Status: **week 0 (measurement)**. MVP-1 is not built yet. The project builds MVP-1 only if the
week 0 data passes the stop rule (see below).

## Repository layout

| Path | Content |
|---|---|
| `week0/` | Measurement tools (Python, standard library only). Hooks, incident detection, baseline, routing questions. |
| `crates/` | Rust workspace for MVP-1. Scaffold only: `matricisd` (daemon), `matricis` (CLI), `matricis-hook`, `matricis-core`. |
| `crates/matricis-core/migrations/` | Data model v0 (SQLite, FTS5). |
| `docs/decisions.md` | Decision log (D-001 and later). |
| `docs/week0-runbook.md` | What to run in week 0, and what Owner must do. |

## Use the router from an agent

Status: off by default and not developed further (D-011). The A/B test showed no token saving.

- Claude Code: `claude mcp add --scope user matricis -- matricis mcp`, or `--mcp-config` with
  `{"mcpServers":{"matricis":{"command":"matricis","args":["mcp"]}}}`.
- Codex: in `~/.codex/config.toml`, add `[mcp_servers.matricis]` with `command = "matricis"` and `args = ["mcp"]`.
- Route injection at each prompt: env `MATRICIS_ROUTE_INJECT=1` for one session, or `route_inject = true` in
  `config.toml` for all sessions.

## Lean profile for automated agent runs

For `claude -p` runs that do one clear coding task, use these flags (D-011):

```
--tools Bash,Edit,Glob,Grep,Read,Write --disable-slash-commands --exclude-dynamic-system-prompt-sections --strict-mcp-config
```

The coordination hooks stay active. On 10 tasks the cost was 39 % lower and all hidden tests passed (M9).

## Watchdog

The daemon reports hook handlers that run longer than 10 s (`GET /v0/health`). The tray restarts the
daemon when it sees one, at most once in 10 minutes, and adds one line to `watchdog.log`.

## Stop rule

If the baseline shows fewer than 1 confirmed overlap or wrong-location incident each week,
do not build MVP-1. `python week0/w0.py analyze` computes this verdict.

## Specification

The MVP-1 specification and the research document are Claude Docs in the Matricis-Brain project.
This repository does not copy them. `docs/decisions.md` keeps the decisions.
