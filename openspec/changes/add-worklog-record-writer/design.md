# Design

## Context

D-014 makes Basic Memory the store and search engine of the work log. AGENTS.md rule 6 forbids a second
memory store. Basic Memory indexes a folder of Markdown files. Relations use the form `- relation [[Target]]`,
and custom front matter fields can be filtered in search. The writer only puts files in that folder.

## Goals / Non-Goals

**Goals:**

- One function that checks a record and writes one file, with no partial files.
- The same validation rules as `spec/schemas/record.v0` and its examples.

**Non-Goals:**

- Search, ranking, embeddings, MCP tools. Basic Memory provides them.
- A general JSON Schema validator in Rust. The writer checks only the record rules.

## Decisions

1. **Module `worklog.rs` in `matricis-core`.** The core already holds the store and the router. The CLI and the
   daemon depend on the core, and the core depends on neither. Alternative: a new crate. Rejected, because one
   module with one caller does not need a crate.
2. **Hand-written front matter.** The fields are fixed and flat. Values are written as quoted YAML strings,
   numbers or booleans. Alternative: `serde_yaml`. Rejected: no new dependency for 12 flat fields.
3. **Atomic, append-only write.** Write to `<id>.md.tmp` in the same folder, then create the target with
   `OpenOptions::create_new` semantics through a hard rename that fails if the target exists. A failure leaves
   no target file.
4. **Validation as a port of `record.v0`.** Rust tests read the files in `spec/schemas/examples/record.*.json`.
   Each valid example must pass and each invalid example must fail. This keeps Rust and the schema in step,
   like the M2 differential test.
5. **No trait.** There is one writer and one caller. A `RecordSink` trait is added only when a second
   implementation exists.

## Planned files

| File | Change |
| --- | --- |
| `crates/matricis-core/src/worklog.rs` | New |
| `crates/matricis-core/src/lib.rs` | Add `pub mod worklog;` |
| `crates/matricis-core/tests/worklog.rs` | New |
| `crates/matricis-cli/src/args.rs` | Add the `record write` subcommand |
| `crates/matricis-cli/src/lib.rs` | Call the writer |
| `crates/matricis-cli/src/settings.rs` | Read `worklog_dir` |
| `crates/matricis-cli/tests/cli.rs` | One test for the subcommand |

Estimated diff: 300 to 380 changed lines.

## Design checklist

| Item | Answer |
| --- | --- |
| Single responsibility of each new type | `Record` holds data. `validate()` checks rules. `write_record()` writes one file. |
| Dependency direction | CLI to core only. The core does not know the CLI or the daemon. |
| Depend on traits where a second implementation exists | No second implementation exists, so no trait (decision 5). |
| No abstraction with one user | Met. |
| Public API growth | `Record`, `RecordError`, `validate`, `write_record`, `render_markdown`. |

## Risks / Trade-offs

- **Basic Memory can change files on sync** (for example, add a `permalink` to the front matter). That breaks
  the append-only rule. Task 1 checks this before any code. If Basic Memory changes files, the writer keeps the
  canonical copy in `<worklog_dir>/.canonical/` and the S1 test reads the indexed copy.
- **The secret check has false positives.** A 64-character hex string can be a log SHA-256, not a token. The
  writer refuses it in summary and body only. Hashes belong in structured fields.
