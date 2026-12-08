# Tasks

## 1. Spike: Basic Memory behaviour

- [ ] 1.1 Install Basic Memory on the owner's machine and point a project at an empty test folder.
- [ ] 1.2 Put one hand-written record file in the folder. Check that search finds it by a field and by a relation.
- [ ] 1.3 Compare the file bytes before and after sync. Record the result in the S1 milestone document.

## 2. Tests first (gate G3)

- [ ] 2.1 Write tests for AC-1 to AC-6 in `crates/matricis-core/tests/worklog.rs`.
- [ ] 2.2 Add the test that runs every `record.*.json` example against `validate()`.
- [ ] 2.3 Run the tests on the base commit. All new tests must fail.

## 3. Implementation

- [ ] 3.1 `Record` and `validate()` (AC-2, examples).
- [ ] 3.2 `render_markdown()` with front matter and relations (AC-1, AC-6).
- [ ] 3.3 `write_record()` with drafts, append-only and the secret check (AC-3, AC-4, AC-5).
- [ ] 3.4 CLI subcommand `matricis record write` and the `worklog_dir` setting.

## 4. Gates

- [ ] 4.1 `cargo test --workspace` and `cargo clippy --workspace --all-targets -- -D warnings`.
- [ ] 4.2 `cargo mutants --in-diff` on the change. No surviving mutant in `worklog.rs`.
- [ ] 4.3 Check that the diff touches only the planned files.
- [ ] 4.4 Critic review on the other provider. Owner merge.
