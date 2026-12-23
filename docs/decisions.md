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
| D-011 | Stop router work for agents (MCP tool and route injection stay, off by default). Use a lean agent profile for automated runs. Keep the coordination hooks until the decision on 17 Dec 2026. | M8: route gave no token saving (-0.4 % cost, n = 10). M9: lean profile gave 39 % lower cost with the same test pass rate. Owner approved, 5 Dec 2026. |
| D-012 | The dashboard keeps its token in localStorage, not sessionStorage. | sessionStorage is lost in a new tab or after a browser restart. Then `/ui` without `#token=` shows "token is missing". The token file is already on disk in the user profile, so the risk does not change. |
| D-013 | When the user opens `/ui` directly (`Sec-Fetch-Site: none` or `same-origin`, `Sec-Fetch-Dest: document`), the daemon puts the token in the page. | With D-012 only, a browser profile that never opened `matricis ui` still showed "token is missing". The guard accepts only a local Host header (no DNS rebinding), the page cannot be framed, and another site cannot read the response. Risk that stays: another Windows user on the same computer can load `/ui`. |
| D-019 | The dashboard shows the tasks of the intake bot at `/ui`. (The first version used `/ui/tasks`.) The page only reads. The bot stays the only writer of `intake.db`, and the owner approves in Telegram. | Owner selected "view only first", 23 Dec 2026. A page that cannot write cannot damage a task. Risk that stays (see D-013): another Windows user on the same computer can load the page and read the task text. D-014 to D-018 are on the branch of PR 1. |
| D-020 | Matricis is one Windows app. `matricis-tray.exe` has the window (WebView2), the tray icon, and the supervision of the daemon and the bot. The data folder is `%USERPROFILE%\.matricis\app`, not `%APPDATA%\matricis`. | Owner, 23 Dec 2026: the start was too complicated for daily use. The Claude desktop app is a Store app, so Windows gives its hooks a private copy of AppData. That copy had an old token and a free `daemon.lock`, and the hooks lost all events of that app from 5 Dec. The window has no settings editor: the settings contain shell commands, so a web page must not write them. |
