# Decision log

| ID | Decision | Reason |
|---|---|---|
| D-001 | Matricis only routes. The provider tools read and search code. | Research doc, section 9.5 |
| D-002 | All formal documents and implementation in ASD-STE100 English. | Owner, 2 Dec 2026 |
| D-003 | MVP-1 = session coordination + FTS5 subfolder routing. Everything else is later. | Readiness review, items 1 and 13 |
| D-004 | Do not build memory capture or compression in MVP-1. claude-mem or Basic Memory is the comparison baseline (group B). | Prior-art review |
| D-005 | One per-user daemon, started at logon, HTTP on 127.0.0.1 with a bearer token. A thin stdio shim for clients that need stdio. No Windows Service. | Readiness review, item 6 |
| D-006 | A worktree for each session is the primary control. Hook blocking is a second layer. Bash writes: detect after the change, not prevent. | Readiness review, item 8 |
| D-007 | Rust. SQLite (WAL) with FTS5 only. No embeddings, no sqlite-vec in MVP-1. | Readiness review, item 14 |
| D-008 | Week 0 tools are Python (standard library only), not Rust. They are temporary. | Measurement must start before MVP-1 code. Rust is not installed on the target machine yet. |
| D-009 | Automatic detection creates candidate incidents only. Only incidents that the owner confirms count for the stop rule. | Heuristics give false positives. The stop rule must not depend on them. |
| D-010 | The week 0 hook logs metadata only and never blocks. It runs with `python -I -S`, so code in the session folder cannot load. | Privacy and fail-open rules (spec, sections 7 and 8). |
| D-011 | Matricis changes direction to the second brain. Router work with the goal to save tokens stops. | Owner, 8 Dec 2026. A/B on Stride: the router adds about 300 tokens to each session; the cost is the fixed context inside the provider harness. |
| D-012 | Proposed: each milestone has a measured stop rule, and the next milestone starts only after it passes. This replaces rule 3 of AGENTS.md when the owner accepts it. | Second brain design, 8 Dec 2026 |
| D-013 | Proposed: OpenSpec is the spec format. Spec Kit only for new repos. | Second brain design, section "Build or reuse" |
| D-014 | Proposed: Basic Memory is the work-log store and search engine. Matricis writes only verified records. Embeddings are allowed for the work log only. Routing stays FTS5 (D-007). | Second brain design, part 4 |
| D-015 | Proposed: council roles run as processes of the official CLIs (`claude -p`, `codex exec`). No direct API calls with login tokens. No dependency on experimental agent teams. | Second brain design, part 2 |
| D-016 | Proposed: the owner acts at gate G1 (spec) and gate G6 (merge) only. | Second brain design, part 3 |
| D-017 | Proposed: the Critic role runs on the other provider from the author. | Second brain design, part 2 |
| D-018 | Proposed: the phone inbox for tickets is GitHub Issues in a private repo. | Second brain design, part 1 |
