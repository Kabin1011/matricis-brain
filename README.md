# Matricis Brain

Matricis is a Windows app for one developer who works with Claude Code and Codex. It changes chat messages
into tasks, and agents do these tasks after an approval. It also shows which session works on which files,
and what each commit changed.

## Install and update

1. Get `MatricisSetup.exe` from the [newest release](https://github.com/Kabin1011/matricis-brain/releases/latest).
2. Start it. Matricis opens at the end. No command line is necessary.

After that, Matricis starts at logon and looks for a new release four times each day. When there is one, Windows shows
a message. Select the message, or "Update" in the menu of the icon. If a new version does not start, the old one
comes back with its data. The old version stays in `%LOCALAPPDATA%\matricis\previous`.

Windows can show a warning for the file from the browser, because it has no paid signature. An update from the menu
gives no such warning. If an update is not possible, the message offers the page of the release.

## The Windows app

- Start: "Matricis" in the Start Menu, or the icon beside the clock. The app starts at logon without a window.
- The app starts the daemon and the Telegram bot without windows, and starts them again after an error.
- The menu of the icon has: open, pause the bot, connect Telegram, bot settings, bot log, appearance, version, update, quit.
- The app follows the light or dark mode of Windows. "Appearance" in the menu selects one mode for the app.
- The bot needs Python 3 and the Claude Code CLI. The window needs WebView2, which is a part of Windows 11.
- Settings of the bot: `%USERPROFILE%\.matricis\intake\bot.json` (template: `proto/intake/bot.example.json`).
  `repos` holds one entry for each repository. The bot asks which repository a new message is for.
  - `agents`, beside `repos`, changes the agents of a step, for example `{"intake": ["haiku"]}`. The steps are in
    `proto/intake/agents.py`. An agent is `opus`, `sonnet`, `haiku` or `codex`.
- Open a task from Telegram or New request. Select Claude or Codex in the task.
  The selector shows the installed command line programs. Sign in to each program before you use it.
  The agent gets the pictures and the files of the request. Ask questions in the task. Select "Start plan". Send feedback before you approve the plan.
  Only an approved agent can edit project files. Claude has the tools of a normal Claude Code session (D-062): local commands,
  the web, your MCP servers and connectors, Claude in Chrome, and a separate browser for tests. It loads a tool when the
  task needs it. Before a push, it asks you in the app and in Telegram. Codex can read and edit files and run local commands.
  Two things are only in the Claude desktop app on Windows: the control of the desktop, and the built-in browser.
  Select "Start check" for an independent turn. It runs the tests, and it does not change files. A test in a browser is not a
  standard step: ask the agent for it, or select "Check in a browser" (Claude only). Use "Request changes" to return to Work.
  Select "Done" when you accept the result. Reopen the task to continue.
- Changing the agent during work requires a new plan. The new agent gets the task and recent conversation.
  An older background session keeps its controls. When it is idle, start a new plan to change to the task agent.
  For the background workflow, see `docs/milestones/I5-hand-over-to-claude-code.md`.
- The bot also offers each repository that a session of Claude Code or Codex uses. "Repositories" in the window
  shows the list. Hide a repository there.
- Forms for the requester: <https://kabin1011.github.io/matricis-brain/>, or "New request" in the window. A form takes files.
  See `docs/milestones/I6-forms-with-files.md`. With the receiver, the page has "Submit", and you select "Accept" in Telegram.
  See `docs/milestones/I7-submit-the-form.md`.
- The older background session gets the task in ASD-STE100 English. A task in a different language is translated one time, and the first
  words stay with it. The texts on the phone stay in Vietnamese (D-036).
- Ask Claude to collect all open questions, or use the button in the list of tasks. Send one reply for them, check it, and send it to the tasks.
- The bot has two commands, `/tasks` and `/help`. Type all other requests as usual text (D-038).
- `/tasks`, or the button "Tasks", lists the open tasks. Select one to start a plan, answer questions or reject the task.
- Type a question about the tasks or about a repository. The bot answers, also while it works. "Ask Claude" in the
  window does the same. See `docs/milestones/I3-questions-and-answers.md`.
- For each other message, the bot asks what it is for. "Web research" does research on the web. "Update Notion" prepares
  changes in Notion, and writes them after your approval. It uses the Notion connector of the Claude account.
  See `docs/milestones/I2-work-away-from-the-computer.md`.

## Development

A push to a pull request builds and tests the app on Windows (`.github/workflows/ci.yml`). The run has a
`MatricisSetup.exe` to try. A merge into `main` that changes the app makes a release. A build on a laptop is
not necessary.

| Path | Content |
|---|---|
| `crates/matricis-tray` | The app: window, icon, menu, updates, and supervision of the daemon and the bot. |
| `crates/matricisd` | The daemon: HTTP on 127.0.0.1 and the pages of the window. |
| `crates/matricis-core` | Rules and data of the daemon. It knows no HTTP and no window. |
| `crates/matricis-hook` | The small program that Claude Code and Codex start at each event. |
| `crates/matricis-cli` | The command line, the installer and the updater. The app uses it as a library. |
| `crates/matricis-setup` | `MatricisSetup.exe`: all programs in one file. |
| `proto/intake` | The bot (Python, standard library only). `matricis.exe` contains these files. |
| `tools/smoke-test.ps1` | Test of the setup program on a real Windows desktop. |
| `docs/decisions.md` | Decision log (D-001 and later). |
| `spec`, `bench`, `proto/router`, `week0` | Specification, experiments and the first measurements. The app does not use them. |

Logs are in `%USERPROFILE%\.matricis\app`: `setup.log` (last install), `matricisd.log` (daemon),
`app.log` (crash of the app). The log of the bot is `%USERPROFILE%\.matricis\intake\bot.log`.

## Use the router from an agent

Status: off by default and not developed further (D-011). The A/B test showed no token saving.

- Claude Code: `claude mcp add --scope user matricis -- matricis mcp`, or `--mcp-config` with
  `{"mcpServers":{"matricis":{"command":"matricis","args":["mcp"]}}}`.
- Codex: in `~/.codex/config.toml`, add `[mcp_servers.matricis]` with `command = "matricis"` and `args = ["mcp"]`.
- Route injection at each prompt: env `MATRICIS_ROUTE_INJECT=1` for one session, or `route_inject = true` in
  `config.toml` for all sessions.

## Lean profile for automated agent runs

For `claude -p` runs that do one clear coding task, use these flags (D-011):

```
--tools Bash,Edit,Glob,Grep,Read,Write --disable-slash-commands --exclude-dynamic-system-prompt-sections --strict-mcp-config
```

The coordination hooks stay active. On 10 tasks the cost was 39 % lower and all hidden tests passed (M9).

## Watchdog

The daemon reports hook handlers that run longer than 10 s (`GET /v0/health`). The tray restarts the
daemon when it sees one, at most once in 10 minutes, and adds one line to `watchdog.log`.

## Specification

The MVP-1 specification and the research document are Claude Docs in the Matricis-Brain project.
This repository does not copy them. `docs/decisions.md` keeps the decisions.
