# Week 0 runbook

Week 0 has two goals:

1. Measure the problem before MVP-1 code starts (stop rule).
2. Get the real hook payloads of Claude Code and Codex on Windows.

All commands run from the repository root. All data goes to `%USERPROFILE%\.matricis\week0`.
Set `MATRICIS_W0_HOME` to use a different folder.

## What is automatic and what is not

| Task (spec section 10) | Automatic | Owner must do |
|---|---|---|
| Incident log (4.1) | The hooks record metadata. `analyze` finds candidates: same file written by two sessions, same subfolder written by two sessions, many reads in other subfolders before the first edit, correction phrases in prompts. | Confirm each candidate (Y or N) and give minutes lost. Log incidents that the hooks cannot see with `w0.py log`. |
| Baseline on 10 tasks (4.2) | `baseline` reads the local transcripts of both tools. It gives tokens, cache share, tool calls before the first edit, and time for each session. | Tag 10 typical sessions with `baseline tag`. |
| 30 routing questions (4.3) | `routing draft` writes about 15 questions with computed ground truth (DIRECT, DEPENDENCY) and empty rows for the rest. | Review each draft row. Write the INDIRECT and CROSS_REPO questions. Set `status` to `APPROVED`. |
| Trial of session-collab-mcp (section 2) | The hooks continue to log during the trial. `phase` tags the events, so the report compares the two phases. | Install the tool and use it for 3 days with two parallel sessions. |
| Hook spike (section 9) | `spy on` records full payloads for 24 hours. | Do one small task in each tool. Remove private text before you share `payloads.jsonl`. |
| Approve MVP-1 scope | No. | The owner decides. |

## Step 1: install the hooks (once)

```powershell
python week0/w0.py install --dry-run
python week0/w0.py install
```

The command adds hooks for SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, Stop and SessionEnd to:

- `%USERPROFILE%\.claude\settings.json` (Claude Code)
- `%USERPROFILE%\.codex\hooks.json` (Codex)

It makes a backup of each file first and keeps all other hooks. Then:

- Codex: open Codex CLI, run `/hooks`, and trust the new hooks. Codex skips hooks that are not trusted.
- Restart open sessions. A session reads the hook settings when it starts.

Cost: each hook call takes approximately 140 ms on this machine (Python start time). The hook never blocks
and always exits 0. Errors go to `hook-errors.log`. To remove the hooks: `python week0/w0.py uninstall`.

## Step 2: the hook spike (1 day)

```powershell
python week0/w0.py spy on --hours 24
```

In each tool, do one small task: read a file, edit a file, run one shell command that writes a file.
Then check `%USERPROFILE%\.matricis\week0\payloads.jsonl`. It contains your prompts. Remove private text before you share it.
The spy stops by itself after 24 hours (`spy off` stops it now).

Questions that the spike answers: which field holds the session ID; is `cwd` the worktree; which field holds the file path
for Edit, Write and apply_patch; what a shell tool payload looks like; does Codex send SessionEnd on Windows.

## Step 3: work as usual for 2 weeks

Add incidents that the hooks cannot see (for example, you explained the same context again):

```powershell
python week0/w0.py log REEXPLAIN 10 "Explained the deploy steps again"
```

Categories: FORGOT_RULE, OVERLAP_SAME_FILE, OVERLAP_SAME_INTENT, WRONG_LOCATION, REEXPLAIN, OTHER.

Once or twice each week:

```powershell
python week0/w0.py analyze
```

Then open `%USERPROFILE%\.matricis\week0\incidents-auto.csv`. For each row, set `confirmed` to Y or N and set `minutes_lost`.
The next `analyze` keeps your values. Only confirmed rows count for the stop rule.

## Step 4: baseline

```powershell
python week0/w0.py baseline --days 14
python week0/w0.py baseline tag <session_id> "Add CSV export to reports"
```

Tag 10 typical tasks. The session IDs are in `baseline-sessions.csv`. Use `--under <folder of your repos>` to keep only the sessions in your repos.

Limits: wall-clock time includes idle time. For Codex, a session that `codex exec` starts from Claude Code is a separate row (source `Claude Code/...`).
"Tool calls before first edit" for Codex counts code-mode `exec` calls, so it is not directly comparable with Claude Code.

## Step 5: routing questions

```powershell
python week0/w0.py routing draft <repo path> <repo path>
```

Open `routing-questions.draft.csv`:

- DIRECT rows name a symbol, so lexical search finds them easily. Rewrite about half of them without the symbol name.
- DEPENDENCY rows use import edges. Check them: the parser reads only relative imports, `@/` and `~/` aliases, and Python imports.
- Write the 8 INDIRECT and 6 CROSS_REPO questions yourself. `routing-units.csv` lists the possible subfolders.
- Set `status` to `APPROVED` on each row that you checked.

Then measure the baseline router (BM25 over file paths only). MVP-1 must be at least 10 points better at recall@5:

```powershell
python week0/w0.py routing eval %USERPROFILE%\.matricis\week0\routing-questions.draft.csv <the same repo paths>
```

Keep the questions private. They describe your code.

## Step 6: trial of session-collab-mcp (3 days)

```powershell
python week0/w0.py phase trial-collab
```

Install session-collab-mcp as its README tells you (https://github.com/leaf76/session-collab-mcp). The install command was not verified here.
Use two parallel sessions on the same repo for 3 days. Then:

```powershell
python week0/w0.py phase baseline
python week0/w0.py analyze
```

The report shows confirmed incidents for each phase. If the trial phase has almost no overlap incidents,
MVP-1 must focus only on intent overlap, Codex enforcement and Bash write detection (spec, section 2).

## Week 0 exit

MVP-1 can start when all items of spec section 10 are complete and `analyze` says CONTINUE.
The owner decides the start. The Rust scaffold in `crates/` needs Rust: install it with rustup (https://rustup.rs).
