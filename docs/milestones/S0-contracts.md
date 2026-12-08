# Milestone S0: contracts for the second brain

Status: DONE 2026-12-08. The exit gate passes. S1 can start.

## Goal

Fix the data contracts, the decisions and the test set before any daemon code for the second brain
(D-011, D-012). S0 has no daemon code.

## Deliverables

| ID | Deliverable | Path |
|---|---|---|
| S0-1 | Decisions D-011 to D-018 accepted. AGENTS.md rules 3 and 6 changed to match D-012 and D-014. | `docs/decisions.md`, `AGENTS.md` |
| S0-2 | JSON schemas v0 for Ticket, Record, CouncilMessage and GateReport, with valid and invalid examples | `spec/schemas/` |
| S0-3 | Reference rules for gate reports that the schema cannot express | `spec/reference/gate_model.py` |
| S0-4 | Memory test set: 60 questions with answers and a gold source section | `spec/memory-eval/questions.v0.jsonl` |
| S0-5 | OpenSpec set up in this repo, and the first S1 change written and validated by hand | `openspec/` |

## Result

| Check | Result |
|---|---|
| `python -m unittest discover -s spec/tests` | 35 pass (M4: 22) |
| `python -m unittest discover -s week0/tests` | 12 pass |
| `openspec validate add-worklog-record-writer --strict` (OpenSpec 2.3.0) | valid |
| Rust | not changed in S0, not run |

### Schemas

- The validator `spec/schemas/minivalidate.py` now supports `minimum`, `maximum`, and a `$ref` into another
  schema file (`handoff.json#/$defs/Ref`). CouncilMessage reuses the Ref of Handoff, so every reference
  carries a commit SHA or a blob hash.
- Each invalid example fails for exactly one error, and the test names the rule
  (`SecondBrainRules.test_each_invalid_example_names_its_rule`). An example cannot pass the test by chance.
- Rules that JSON Schema cannot express are in `gate_model.py`: a gate passes only with at least one check
  and all checks passed; G4 to G6 need a head commit that is not the base commit; check names are unique.

### Memory test set

| Property | Value |
|---|---|
| Questions | 60 (50 English, 10 Vietnamese) |
| Kinds | fact 23, why 15, paraphrase 8, number 7, who 6, when 1 |
| Sources | decisions 13, M1 8, M3 8, M5 6, M6 6, M7 6, M2 5, M4 4, API 4 |
| sha256 | `d0551786f1d3184fcd3f96325309025bf9340a3209e737502b24ce52effd7b40` |

The gold answer of each question is a heading in a repository document. S1 makes one seed record for each
section, so the gold record is the record of that section.

Limits of this set:

- It is not blind. The orchestrator wrote it while it read the sources, so many questions use the words of
  the source. This favours FTS. S1 must add a blind set of at least 20 questions from a writer that does not
  see the records, before the embedding decision.
- Only 1 question asks "when". The S1 blind set must add time questions.
- Do not tune search settings on this set. Report each variant once.

### OpenSpec trial

| Observation | Effect |
|---|---|
| `openspec init --tools none` creates only `openspec/config.yaml` and two empty folders. It does not change `AGENTS.md`. | Safe for this repo. |
| OpenSpec sends anonymous usage data by default. | Set `OPENSPEC_TELEMETRY=0` on every machine that runs it. The first init in the scratch folder ran before the opt-out. |
| `config.yaml` takes project context and rules for each artifact. | The gate rules (AC ids, planned files, 400-line limit, tests first) are in the config, so every change gets them. |
| The first change has 4 files and 191 lines of spec for an estimated 300 to 380 changed lines of code. | Spec volume is about half of the code volume. Measure it again in S3. If spec volume is more than the code for S tickets, use the small lane. |
| `validate --strict` checks the structure (requirements, scenarios, deltas). It does not check the content. | The Critic and the owner still review content at G1. |

## Exit gate

| Criterion | Result |
|---|---|
| Owner accepts the design | Met, 2026-12-08 |
| Test set has 60 questions with answers | Met |

## Next: S1

1. Task 1 of `add-worklog-record-writer`: check if Basic Memory changes files on sync. This runs on the
   owner's machine, or in a cloud session first.
2. A blind question set (at least 20, with time questions), written before any search result is seen.
3. Tests first for AC-1 to AC-6, then the writer.
