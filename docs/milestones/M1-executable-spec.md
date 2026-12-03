# Milestone M1: executable specification

Status: DONE 2026-12-03. Exit criteria met. The router does not meet the MVP-1 routing thresholds yet (see Result).

## Goal

Make the MVP-1 specification executable before Rust code exists. The Rust implementation (M2) must pass
the same fixtures. M1 does not need the Rust toolchain.

## Why now

- Rust and the MSVC build tools are not installed on the target machine yet.
- The week 0 stop rule still decides on the full daemon. The router prototype gives data for the routing
  part of that decision (spec 4.5: recall@5 >= 0.80 and >= +10 points over the path-only baseline).

## Deliverables

| ID | Deliverable | Path | Owner |
|---|---|---|---|
| M1-1 | JSON Schemas v0: Handoff, Report, RouteResult, Overlap, PreToolDecision | `spec/schemas/` | Sonnet subagent |
| M1-2 | Reference model of the coordination rules + 20 scenarios (spec 4.4) | `spec/reference/`, `spec/scenarios/` | Codex worker |
| M1-3 | FTS5 router prototype with deterministic subfolder summaries, and evaluation against the baseline router | `proto/router/` | Sonnet subagent |
| M1-4 | Review, tests, this document | `docs/milestones/` | Opus (orchestrator) |

## Rules for all deliverables

1. Python standard library only. Python 3.12. `sqlite3` has FTS5.
2. ASD-STE100 English in code, comments and documents. No emoji.
3. Tests use `unittest`. Command: `python -m unittest discover -s <folder>`.
4. No private data in the repository. Evaluation output that names files of private repos goes to
   `%USERPROFILE%\.matricis\` only.

## Coordination rules (source for M1-2)

From spec sections 3, 6 and 7:

- Paths are relative to the repo root, with forward slashes. Compare them case-insensitively (Windows).
- Two worktrees of the same repo have the same repo_id. A path in one worktree overlaps the same path in the other.
- Session states: ACTIVE; IDLE after 15 min with no heartbeat (claims stay); EXPIRED after 60 min with no
  heartbeat (claims are released); ENDED at session end (claims are released). Any hook event is a heartbeat.
- A live session is ACTIVE or IDLE.
- PreToolUse with a write tool (Edit, Write, MultiEdit, NotebookEdit, apply_patch) on a path that another live
  session claims: decision `deny`, overlap level BLOCK, kind PATH. This is the only case that gives BLOCK.
- Else, the write auto-claims the path (source AUTO_EDIT, TTL 120 min) and the decision is `allow`.
  WARN overlaps go into the result as additional context.
- Overlap kinds and levels:
  - PATH (BLOCK): same path, write tool, other live session holds the claim.
  - SYMBOL (WARN): same path and same symbol in two declared intents.
  - NEIGHBOUR (WARN): a planned or claimed path of another live session is in the same unit, or in a unit
    with a direct import edge. A unit is the folder of the path, at most 2 levels below the repo root.
  - INTENT_TEXT (WARN): the task texts of two live intents in the same repo are similar
    (reference rule: Jaccard similarity of lower-case word sets without stop words >= 0.4).
- A write by a shell tool is not blocked. A file-system write event on a path that another live session claims
  creates an ALERT to both sessions.
- A claim expires at expires_at (default TTL 120 min, maximum 480 min).
- Independent tasks (different units, no import edge, different intent text) get no BLOCK and no WARN.
- Added in review: only write tools get overlaps (a read of a claimed file is not a conflict). A session that has
  claims but no declared intent also counts for NEIGHBOUR, because hooks claim paths automatically. Files at the
  repo root do not make a NEIGHBOUR overlap. Claims are keyed by (repo_id, path). A shell write event can name the
  writer session (from the PostToolUse git snapshot); a write by the claim owner gives no alert.

## Exit criteria

- All tests pass in `spec/` and `proto/router/`.
- The 20 scenarios pass in the reference model.
- The router evaluation runs on the owner's repos and gives recall@1 and recall@5 for the FTS5 router and for the
  baseline router. The result goes into this document (numbers only, no private names).

## Result

### Tests

| Suite | Command | Result |
|---|---|---|
| Schemas (M1-1) | `python -m unittest discover -s spec/tests -p "test_schemas.py"` | 13 pass |
| Coordination model (M1-2) | `python -m unittest discover -s spec/tests -p "test_coord_model.py"` | 9 pass, all 20 scenarios |
| Router (M1-3) | `python -m unittest discover -s proto/router/tests` | 11 pass |
| Week 0 tools | `python -m unittest discover -s week0/tests` | 12 pass |

### Orchestrator review of M1-2 (defects found and fixed)

1. Claims were keyed by path only. A claim in a second repo replaced the claim in the first repo.
2. NEIGHBOUR used only sessions with a declared intent. Sessions with only automatic claims (the usual case) gave no warning.
3. The unit function used the file name as part of the unit.
4. Read tools got NEIGHBOUR warnings. A read of a claimed file is not a conflict.

### Router evaluation (owner's 5 local repos, 61 units, 15 machine-made DRAFT questions, k = 5)

| Router | recall@1 | recall@5 |
|---|---|---|
| Baseline (BM25 over file paths) | 0.13 | 0.47 |
| FTS5 over deterministic summaries (path:summary weight 3:1) | 0.47 | 0.60 |

- route() latency: p50 0.22 ms, p95 0.3 ms. Index build: 2.4 s warm, 34.7 s cold (5 repos).
- Threshold recall@5 >= 0.80: NOT MET. Gain over baseline: +13 points (threshold +10: met, but on a weak set).
- When the search is limited to the repo of the question, the baseline gets recall@5 1.00 and FTS5 gets 0.87.
  Each repo has approximately 12 units, so a cross-repo search is the only non-trivial test.
- The question set is machine-made. DIRECT questions contain the symbol name. No INDIRECT or CROSS_REPO
  questions exist yet. These numbers do not support a conclusion. Do not tune the router on this set.

### Decisions for M2

- The owner must write and approve the INDIRECT and CROSS_REPO questions before router tuning (overfit risk).
- Known router gap: the 40-symbol cap drops symbols in large units (2 of 3 recall@5 misses).
- M2 (Rust core) starts when the Rust toolchain and the MSVC build tools are installed. The Rust code must pass
  the M1 scenarios and schemas.

## Addendum 2026-12-03: blind question set

An Opus subagent wrote 8 INDIRECT and 6 CROSS_REPO questions on the owner's request. It did not see the router
code or any score. It checked each answer in the code. The orchestrator checked that each answer is a known unit
and that no INDIRECT question uses a word of its answer path. The set was frozen (sha256 recorded in the private
data folder) before the evaluation. The set stays private.

| Router | INDIRECT @1 / @5 (n=8) | CROSS_REPO @1 / @5 (n=6) | ALL @1 / @5 (n=14) |
|---|---|---|---|
| Baseline (BM25 over file paths) | 0.12 / 0.50 | 0.17 / 0.67 | 0.14 / 0.57 |
| FTS5, weights 3:1 (selected in M1) | 0.38 / 0.50 | 0.33 / 0.83 | 0.36 / 0.64 |
| FTS5, weights 1:3 | 0.50 / 0.62 | 0.50 / 0.67 | 0.50 / 0.64 |

- recall@5: 0.64 against the threshold 0.80. NOT MET.
- Gain over baseline at recall@5: +7 points against the threshold +10. NOT MET.
- recall@1 is clearly better (0.36 to 0.50 against 0.14). The router puts a correct unit first more often,
  but it does not find more correct units in the top 5.
- n = 14. One question is 7 points. The result is a direction, not a proof.

### Conclusion

Deterministic lexical summaries are not sufficient for questions that describe behaviour. Two options for M2,
to be measured on this frozen set and on a second set that is written later (to control overfit):

1. Add a small local embedding model over the same summaries (hybrid BM25 + vector), as the research doc 9.1 proposes.
2. Add a short behaviour description for each unit, written once by an LLM and stored with the source hash.
   This costs tokens at index time and needs a staleness rule.

Do not tune weights on this set. The weight result 1:3 is shown only for information.
