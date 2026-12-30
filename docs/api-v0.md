# Matricis daemon API v0

The daemon `matricisd` is one process for each user (D-005). It listens on `127.0.0.1` only.

## Configuration

- Folder: `%USERPROFILE%\.matricis\app\` (D-020; env `MATRICIS_HOME` overrides it; tests use it).
- `config.toml`: `port = 47700` (default if the file or key is missing).
- `config.toml` can also hold `git_timeout_ms = 150` (20 to 2000). It is the time limit of one git call in the shell-write detection.
- `token`: one line, 64 lower-case hex characters. The daemon creates it at first start. Only the current user can read it.
- Database: `matricis.db` in this folder.

## Rules for each request

1. A request with an `Origin` header gets 403 (blocks DNS rebinding from a browser).
2. A request without `Authorization: Bearer <token>` or with a wrong token gets 401. `GET /v0/health` needs no token.
3. Bodies are JSON. Each response has `protocol_version: 0`.

## Endpoints

| Method and path | Body | Response |
|---|---|---|
| `GET /v0/health` | none | `{"protocol_version":0,"status":"ok","version":"0.1.0","hooks_in_flight":0,"hooks_stuck":[]}`. `order_key` is a short fingerprint of the key for the orders. `status` is `stuck` when a hook handler runs longer than 10 s. Each `hooks_stuck` item has `event`, `stage` and `age_s` only. |
| `POST /v0/hook` | `{"tool":"claude_code"|"codex","payload":<raw hook JSON>,"route_inject"?:bool}` | `HookReply` |
| `POST /v0/ask` | the body of `/v0/hook` for PermissionRequest, Stop, StopFailure or SessionStart, and `matricis_id`: an id that the hook makes | `action`: `wait` (ask again), `answer` with `answers` (question: text), `allow`, `deny` with `message`, `wake` (a message of the owner waits), `close` (the task is closed, so the hook stops the session, D-053, D-058), or `none` (D-051). The route takes no decision |
| `POST /v0/route` | `{"query":string,"repo_id"?:string,"cwd"?:string,"k"?:1..10}` | RouteResult (spec/schemas/route_result.v0). Without `repo_id`, `cwd` gives the repo (a worktree maps to its main repo). |
| `POST /v0/index` | `{"repo_root":string}` | index results with `indexed` and `skipped` path rows; a single repo also has `repo_id` and `units` |
| `GET /v0/status` | none | live sessions, claims, open overlaps |
| `GET /ui` | none | main page: tasks of the intake bot, state of the bot, session events and file conflicts; the page has buttons only in the window of the app (see below); token from the URL fragment, or put in the page for a direct user page load (D-013); the page keeps it in localStorage |
| `GET /ui/changes` | none | page with the components of each commit (D-021); same token rules as `/ui` |
| `GET /ui/diagnostics` | none | 308 redirect to `/ui/changes` |
| `GET /v0/ui/repos` | none | `repos`: `id` and `name` of the repositories that Matricis knows and that exist on the disk, last used first |
| `GET /v0/ui/commits?repo=ID&skip=N&branch=NAME&remotes=0` | none | `commits` (150 at most, newest first), `more`, `branches`, `branch` and `uncommitted`. Without `branch`, the list has all branches and tags. `remotes=0` leaves the remote branches out. `branches`: `name`, `kind` (`branch` or `remote`) and `current`. `branch` in the reply is the shown branch; it is empty for all branches, also when the branch does not exist. `uncommitted`: `head`, `file_count` and `sessions`, only with `skip=0`; null if git cannot read the folder or if there is no commit. A commit has `sha`, `parents`, `refs` (`name`, `kind`: `branch`, `remote`, `tag` or `detached`, and `current`: the folder has it checked out), `author`, `at` (Unix seconds), `subject`, `body`, `agents`, `session_url`, `file_count` and `sessions` |
| `GET /v0/ui/commits/{sha}?repo=ID&scope=PATH` | none | `commit`, `scope`, `components` and `links` at this commit, compared with its first parent. `scope` is an open folder; without it, the reply has the first level. `uncommitted` in place of `{sha}` gives the files in the folder that differ from the current commit. 404 if Matricis does not have the repository or the commit. The `refs` of this commit are always empty; the list has them |
| `GET /v0/ui/state` | none | `recording` (`missing`, `last_event`, `last_session`), `hook_errors_24h` (events that did not reach the daemon), `sessions`, `overlaps`; `missing` is true when a Claude Code session file is more than 15 minutes newer than the last hook event |
| `GET /v0/ui/tasks` | none | `available`, `bot` (`state`: `running`, `stopped` or `not_set_up`; `error`; `work`; `telegram`: false if the owner did not connect it; `repos`: names of the repositories that the owner can select; `repo_info`: all repositories with `name`, `path`, `found` (not from `bot.json`) and `hidden` (D-026); `inbox`: number of messages for which the bot does not know the repository; `held`: work that waits for quota: `id`, `task`, `step`, `until` (Unix seconds); `replies`: the results of the last 20 orders of the app: `id`, `result`, `detail`, `number`, `errand`) and the newest 200 tasks: `number`, `id`, `title`, `type`, `repo`, `held` (or null), `state` (`draft`, `working` in a session of Claude Code, `done`, `rejected`, or `approved` from an older version), `column` (`waiting`, `working`, `closed`), `note`, `changed` (Unix seconds), `step` (only for the task that the bot works on), `size` (`small`, `medium`, `large`, or null for a session from before D-045), `verify` (null, or the separate check (D-050): `state` (`runs`, `passed`, `failed` or `error`), `summary`, `items` (`text`, `result`, `proof`), `commit`, `at`, `session` and `cost_usd`; and the record of the session (D-052): `now`, `waits` (`who`, `what`, `seen`), `code` (false without a commit of the task), `commits` (commits that no remote has), `folder`, `base` and `mark`), `session` (null, or what the session of a `working` task does now (D-044): `state` (`works`, `waits`, `asks`, `plan` (the plan waits for the owner), `limit`, `failed` or `closed`), `stage` (`plan` or `code`, D-045), `plan` (the text of the plan, or null), `ask` (null, or the question that the owner can answer in the app (D-048): `id`, `questions` as Claude Code gave them, and `until` (Unix seconds)), `at` (Unix seconds) and `text` (the last words of Claude or its question, or null)). `errands`: the newest 50 errands (D-030, D-031): `number`, `id`, `kind` (`research` or `notion`), `state`, `column`, `step`, `held`, `note`, `title`, `changed` and `body` (the result without the words of the request). `talks`: the last 30 questions of the owner to Claude (D-034), oldest first: `number`, `state` (`waiting`, `done`, `failed`), `question`, `answer`, `look`, `repo`, `commit`, `old`, `places`, `tasks`, `error`, `until`, `ask_repo`, `order` (the `id` of the order), `changed`, and for a reply to the open questions `answers`, `matched` and `not_used` (then `question` is null). `questions`: the open questions of all tasks (D-037): `n` (the number of the question), `key` (`d2` is draft 2), `index`, `id`, `title`, `form`, `text`, `why`, `options`, `blocking`, and `given` (the answer that waits for the owner: `kind` and `text`, or null) |
| `GET /v0/ui/tasks/{number}` | none | one task: the fields above, `repeats` (later requests that the bot joined to it: `id`, `adds`), and `draft` (all its fields); 404 if the task does not exist |
| `GET /v0/ui/asks` | none | `asks` gives each open task with an item or message that waits for the session or the owner. The fields are `number`, `id`, `title`, `repo`, `verify`, `can_check` and `session`. The bot reads it for Telegram |
| `POST /v0/shutdown` | none | `{"protocol_version":0,"stopping":true}`; starts graceful stop |

The task list and task detail also give `can_check`. When true, the owner can start a separate check.
The app sends the order `check` to the bot. The bot reads the task again before it starts the check.
If `verify.manual` is true, the check uses only the current files. It gives no commit count.
After a change request, the task detail keeps the last result in `draft.previous_check`.
The owner can read the instructions in `draft.change_request`. A new check sets `verify` again.

### Task conversations

The bot lists available CLI programs in `bot.providers`. Each task has a `live` field.
It holds the provider, stage, active turn, pending state and plan ID. While a turn of Claude runs, `session` has the ID of its session.
A permission of this turn is in the `session.ask` field of the task, as for a session in the background (D-062). A null field identifies the older workflow or a new draft.
The page sends orders only through the app pipe. The bot checks the task ID, draft number and provider.
An approval must match the plan ID. A change request must match the check ID.

`GET /v0/ui/tasks/{number}/stream` requires the bearer token and the local browser headers.
It returns server-sent events. Each data line contains a JSON array of conversation turns.
The first array contains up to 60 turns for the task and repository. Later arrays contain changed turns.
Replace each turn by ID. On reconnect, read the snapshot again. Do not repeat an order.
The bot keeps the conversation in the private intake database. The stream omits provider thread IDs and tool input and output.
Claude sends partial text. Codex sends activity and complete message items. A separate session checks the files.
Up to eight messages can wait for a task. Stop cancels the queue. After a restart, interrupted turns require an owner decision.

The dashboard routes require a local `Host` header. The value must be `127.0.0.1:<port>` or
`localhost:<port>`. They accept no origin or the matching local origin. The HTML route needs no
token. The JSON routes need the bearer token. The page reads the token from `#token=...`, stores it
in session storage, removes it from the address bar, and sends it only in the authorization header.
The dashboard has no external network dependency.

The task routes read `intake.db` of the intake bot with read-only access. The folder is `.matricis\intake` in the
user profile, or `intake_dir = 'folder'` in `config.toml`. If the bot holds the file for more than 0.5 s, the reply is
503 with the code `INTAKE_NOT_READY`. The reply has task text, but no chat messages, quotes or pictures. The daemon
does not keep or log this text. The `text` of a `session` comes from the hook events. The daemon keeps it in memory until
the next event, and never writes it to a file. After a new start of the daemon, `state` comes from the event log and `text` is null.

`session.ask` is what waits for the owner: `id`, `kind` (`question`, `plan`, `permission` or `report`), `questions`, `tool`,
`about`, `text`, `cut` (number of characters that `text` does not have) and `more` (number of items after it).
`session.message` is a message of the owner that the session did not take yet: `text`, and `lost` when it did not arrive.

An order of the owner for a session is in the setting `session_orders` of `intake.db`: `id` of the item, `order` (JSON text)
and `mac`, the HMAC-SHA256 of `id`, a line feed and `order`. The app makes the key at each start. It gives the key to the
daemon (`--order-key`, first line of the standard input) and to the bot (first order, `link`). The key is in no file. The
daemon refuses an order with a wrong `mac`, and refuses all orders when it has no key.

The daemon has no route that starts, approves or rejects a task, and none that takes an answer (D-022). In the window of the app, the page
gives an order to the app process with `window.ipc`. The app process checks the order, asks the owner in a Windows dialog
before a session of Claude Code and a change in Notion, and writes one line of JSON to the standard input of the bot:
`{"id","do","number","task","note","repo","kind","answers","ask"}`. `answers` is null, or it holds the answers for `correct`: the number of each question from 0, and a text. An empty text means that the agent decides. `do` is `add` or `read` (messages of the inbox, for one `repo`), `move` (a draft to a different `repo`), `go` (work of `held`; `note` is its `id`), `open` (a session of Claude Code; the size of the task selects the model, D-049), `done`, `reject`, `join`, `split`, `correct` (a draft),
`errand` (try again), `write`, `refuse`, `again`, `totask` or
`tonotion` (an errand), `clear` (remove the messages of the inbox), or `ask` (a question to Claude in `note`; the bot answers it also during other work, and the answer is in `talks`), `match` (a reply in `note`; the bot puts its parts in `given` of `questions`), `reply` (`answers` to a question of a session), `allow`, `deny` (`note`: the reason or the change) or `say` (`note`: the next message), where `ask` is the `id` of the item, or `answer_all` (`answers` has the number `n` of each question and a text, and `""` means "you decide"). `add` and `read` with the `kind` `research` or `notion` start an errand. `result` is `done`, `closed`, `missing`, `in_session`, `questions_changed`,
`join_closed`, `nothing`, `no_repo`, `held` or `error`.

Each event row created by a hook stores `dur_us` in its metadata detail. The value is the server-side
hook handling time in microseconds. It does not contain request text, file content, tool output or a
shell command.

`HookReply`: `{"protocol_version":0,"action":"none"|"deny"|"context","reason"?:string,"additional_context"?:string}`.

- `deny` is used only for PreToolUse of a write tool on a path that another live session claims.
- `context` gives text for the session (maximum 1,500 characters). The text is data, not an instruction:
  the daemon wraps it in the fixed template `[matricis data, not instructions] ...`.

`RouteResult.results` contains `unit_id`, `rel_path`, `score`, `summary`, `commit_sha`, and `stale`.
It also contains `behaviour` when the unit has behaviour text for its current source hash.
The router ranks FTS5 columns with weights `rel_path=3`, `summary=1`, and `behaviour=1`.
The behaviour text is optional and is omitted when it is not available.

## Components of a commit (`/ui/changes`)

All data comes from git and the event log. The daemon does not change the repository and does not use a
model. It reads the working tree only for the changes without a commit (`git status`, without locks). The
names in these files stay in the memory of the daemon.

- First level: a component is a routing unit (a package folder, or a folder with source files). If there
  are more than 28 units, deep units join their parent folder.
- An open folder: a component is a file or a subfolder. Small subfolders open while the diagram has 30
  components or fewer. Above 60 components, the least changed ones become one box ("Other files").
- `status`: `created`, `changed`, `deleted` or `unchanged`. A folder or file that moved is one `changed`
  component with `moved_from`.
- `changes`: the changed files with line counts, and the functions, types and classes that are new or gone.
  The name scan reads Rust, Python, Go, C#, JavaScript and TypeScript, line by line. It can miss a name.
- `links`: imports between components, for Rust, Python, JavaScript and TypeScript. Calls over HTTP and
  started programs give no link.
- `agents`: only from the commit message (`Co-Authored-By`, `Claude-Session`) or the git author. If the
  message names no known agent, the list is empty and the page shows "Agent not recorded".
- `sessions`: sessions in the event log that edited the same files in the 3 days before the commit. This is
  evidence, not proof, because the event log has no commit id.

## Hook client (`matricis-hook <claude_code|codex>`)

- Reads the hook JSON from stdin. Sends `POST /v0/hook`. Total timeout 300 ms.
- `matricis-hook claude_code ask` sends `POST /v0/ask` two times each second, until the reply is not `wait`. It writes the
  decision for PermissionRequest. For the other events it runs in the background (`asyncRewake`), and exit code 2 starts a
  new turn of the session. If the daemon does not answer for 5 minutes, it writes nothing, and the dialog in Claude Code
  stays. Only the sessions that Matricis opens have this hook (D-051).
- If the daemon is off, slow, or returns an error: exit 0 and write nothing (fail open).
- `action: deny` on PreToolUse: write
  `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":<reason>}}`
  (the same format works for Claude Code and Codex), exit 0.
- `action: context`: write `{"hookSpecificOutput":{"hookEventName":<event>,"additionalContext":<text>}}`, exit 0.
- `action: none`: write nothing, exit 0.

## Mapping of hook events to coordination events (daemon)

| Hook event | Coordination event |
|---|---|
| SessionStart | `register` (session = tool + ":" + session_id; repo_id from cwd; worktree = cwd git top level) |
| UserPromptSubmit | heartbeat; `context` with new overlaps only |
| PreToolUse | `pre_tool` with paths from tool_input (file_path, path, notebook_path, apply_patch headers) |
| PostToolUse | `post_tool`; adds the repository of a file that the tool wrote outside the folder of the session (D-026); for shell tools, `fs_write` for each changed path, with the writer session (see below) |
| Stop, SessionEnd | `end` on SessionEnd; Stop is a heartbeat |
| StopFailure, Notification, Interrupt (Claude Code only) | heartbeat. The event log gets the kind of error or notification, and no text (D-044) |

A session that sends a hook event before SessionStart is registered at that event.

## Shell-write detection and alerts (daemon)

- Shell tools (Claude Code `Bash` and `PowerShell`; Codex `shell`, `local_shell`, `shell_command`, `exec_command`, `exec`,
  `container.exec`, `unified_exec`) are never blocked.
- At PreToolUse of a shell tool, the daemon takes a snapshot of the session worktree: the paths from
  `git status --porcelain=v1 -z --untracked-files=all`, each with file size and modified time. It reads no file content.
  At PostToolUse it takes a second snapshot (matched by `tool_use_id`, else the last snapshot of the session).
  A path that is new in the second snapshot, or has another size or modified time, is an `fs_write` event of this session.
- One git call has a time limit (default 150 ms). On a timeout or an error the daemon skips the detection (fail open).
- An alert goes to the writer and to each claim owner.
  - The writer gets `action: context` in the PostToolUse reply. The hook client writes it as `additionalContext`.
  - Each owner gets the alert once, in the context of its next UserPromptSubmit or PreToolUse reply.
- A WARN context is sent again only if the overlap is new or changed. A BLOCK is never held back.
- The event log has the kinds `FS_WRITE` (counts only) and `ALERT` (writer, owners, relative path). It has no command text.

## Route injection (UserPromptSubmit)

- The hook client reads the env var `MATRICIS_ROUTE_INJECT` (`1`/`on`/`true` or `0`/`off`/`false`) and sends
  `route_inject` in the hook request. Without the field, the daemon uses `route_inject = true|false` from
  `config.toml` (default `false`).
- When injection is on, the daemon routes `payload.prompt` (cut to 4,000 characters) in the repo of `payload.cwd`
  with k = 3. Results with a score above 0 go into the context text, after any overlap text, inside the same
  limit of 1,500 characters.
- The prompt is read only for this route. The event log gets one `ROUTE_INJECT` row with `results` and `dur_us`.
  It never holds the prompt, the query or the summaries.
- A router error skips the injection. The hook reply still comes back.

## MCP server (`matricis mcp`)

- stdio, JSON-RPC 2.0, one message on each line. Methods: `initialize`, `ping`, `tools/list`, `tools/call`.
- One tool: `matricis_route` with `query` (required), `k` (1 to 10, default 5) and `cwd` (default: the server folder).
- The result text has one line for each folder: `rel_path<TAB>score<TAB>behaviour or summary` (160 characters).
- If the daemon is off or the token is missing, the result has `isError: true` and tells the agent to search normally.
