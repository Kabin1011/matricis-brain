# Matricis Brain

Matricis gives parallel Claude Code and Codex sessions on one Windows machine a shared view:
which session works on which files and intent, and which subfolder of a repo is relevant to a task.

Status: **direction change (8 Dec 2026)**. The coordination hooks (M2 to M7) work. The router does not
save tokens (D-011), so the project changes direction to a second brain: tickets, an agent council,
spec gates and a verified work log. The design is a Claude Doc in the Matricis-Brain project. The owner
accepted it on 8 Dec 2026. Decisions D-011 to D-018 are in `docs/decisions.md`. Milestone S0 is done
(`docs/milestones/S0-contracts.md`). S1 (work-log memory) is next. The week 0 stop rule check on
17 Dec 2026 still decides the future of the coordination hooks.

## Repository layout

| Path | Content |
|---|---|
| `week0/` | Measurement tools (Python, standard library only). Hooks, incident detection, baseline, routing questions. |
| `crates/` | Rust workspace: `matricisd` (daemon), `matricis` (CLI), `matricis-hook`, `matricis-core`, `matricis-tray`. |
| `crates/matricis-core/migrations/` | Data model v0 (SQLite, FTS5). |
| `docs/decisions.md` | Decision log (D-001 and later). |
| `docs/milestones/` | One document for each milestone (M1 to M7, S0 and later). |
| `spec/` | Schemas, reference models and test sets. `spec/memory-eval/` is the work-log memory test set. |
| `openspec/` | OpenSpec changes and specs (D-013). Set `OPENSPEC_TELEMETRY=0` before you run `openspec`. |
| `docs/week0-runbook.md` | What to run in week 0, and what Owner must do. |

## Stop rule

If the baseline shows fewer than 1 confirmed overlap or wrong-location incident each week,
do not build MVP-1. `python week0/w0.py analyze` computes this verdict.

## Specification

The MVP-1 specification and the research document are Claude Docs in the Matricis-Brain project.
This repository does not copy them. `docs/decisions.md` keeps the decisions.
