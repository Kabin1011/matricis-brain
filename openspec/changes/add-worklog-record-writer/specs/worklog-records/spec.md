# Spec Delta

## Purpose

The work log keeps one Markdown record for each unit of finished work, so that agents can find what was done,
by whom, and at which commit.

## ADDED Requirements

### Requirement: Write a valid record as one Markdown file
The writer SHALL write each valid record to `<worklog_dir>/<type>/<id>.md`. The file SHALL start with YAML
front matter that holds every field of the record except `body`, followed by the body text.

#### Scenario: AC-1 a verified record is written
- **WHEN** the writer gets a record that is valid against `record.v0` and has `verified: true`
- **THEN** the file `<worklog_dir>/<type>/<id>.md` exists
- **AND** its front matter holds `id`, `type`, `author_role`, `provider`, `author_model`, `created_at`, `verified`, `verified_by`, `commit_sha` and `summary` with the same values

### Requirement: Reject an invalid record
The writer SHALL refuse a record that is not valid against `record.v0` and SHALL write nothing.

#### Scenario: AC-2 a verified record without commit SHA is refused
- **WHEN** the writer gets a record with `verified: true` and no `commit_sha`
- **THEN** the writer returns an error that names `commit_sha`
- **AND** no file is created

### Requirement: Records are append-only
The writer SHALL never change or replace an existing record file. A correction SHALL be a new record
with `supersedes`.

#### Scenario: AC-3 a second write with the same id is refused
- **WHEN** a file for the record id already exists
- **THEN** the writer returns an error that names the id
- **AND** the existing file has the same bytes as before

### Requirement: Unverified records stay out of the default search
The writer SHALL write a record with `verified: false` under `<worklog_dir>/drafts/<type>/<id>.md`.

#### Scenario: AC-4 an unverified run record goes to drafts
- **WHEN** the writer gets a valid record with `verified: false`
- **THEN** the file is created under `drafts/` and not under `<type>/`

### Requirement: No secrets in records
The writer SHALL refuse a record whose summary or body contains text that looks like a secret.

#### Scenario: AC-5 a record with a token is refused
- **WHEN** the summary or body contains a 64-character hex string, a string that starts with `sk-`, or the text `BEGIN PRIVATE KEY`
- **THEN** the writer returns an error that names the field and does not show the secret
- **AND** no file is created

### Requirement: Links become Basic Memory relations
The writer SHALL write each id in `links` as a relation line, so that Basic Memory can walk from a record
to its ticket and to related records.

#### Scenario: AC-6 links are written as relations
- **WHEN** a valid record has `links: ["T-2026-0001"]`
- **THEN** the file ends with a `## Relations` section that has the line `- relates_to [[T-2026-0001]]`
