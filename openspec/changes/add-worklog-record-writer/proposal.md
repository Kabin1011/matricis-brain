# Proposal

## Why

Milestone S1 needs a work log that all agents can search (part 4 of the second brain design, D-014).
Basic Memory stores and searches Markdown notes. Matricis must write the notes, because only Matricis
knows which work passed the gates. Today no code writes records, so the S1 memory test has nothing to search.

Milestone: S1. Ticket: none yet (the ticket store comes in S2).

## What Changes

- Add a record writer to `matricis-core`. It takes one record (schema `spec/schemas/record.v0`), checks it,
  and writes it as one Markdown file with YAML front matter into the work-log folder of Basic Memory.
- Add the command `matricis record write <file.json>` to the CLI.
- Add the setting `worklog_dir` to `config.toml`.

Non-goals:

- No search code. Agents search through the Basic Memory MCP server.
- No choice of embedding model. The S1 memory test decides it.
- No import of the M1 to M7 documents. A separate change does the seed import.
- No council and no Archivist role yet. The CLI is the only caller in this change.

## Capabilities

### New Capabilities

- `worklog-records`: write verified work-log records as Markdown files that Basic Memory can index,
  with append-only rules and a secret check.

### Modified Capabilities

None.

## Impact

- New module `crates/matricis-core/src/worklog.rs` and its tests.
- New CLI subcommand. New optional setting in `config.toml`.
- New dependency: none. YAML front matter is written by hand from known fields.
