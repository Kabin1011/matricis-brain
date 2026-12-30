# I5: A normal session writes the code

Date: 25 December 2026. Decisions: D-043, D-044, D-045, D-047, D-048, D-049, D-050, D-051, D-058. Code: `proto/intake/handoff.py`,
`proto/intake/verify.py`, `proto/intake/sessions.py`.

## Reason

One real task was done in both ways (`I4-one-session-for-each-task.md`). Matricis cost 2.32 USD, and a normal session
cost 1.76 USD. The owner decided that Matricis takes the request, asks the questions and keeps the list of tasks. A normal
session of Claude Code does the code.

## Flow

1. A message becomes a task, and the owner answers the questions. This does not read the code any more. The task gets the
   exact words of each answer at once, without a model (D-047).
2. "Start plan" translates the notes and answers of the owner. The intake translated the task already (D-056).
   It then starts Claude Code in the background, in the folder of
   the repository. No window opens (D-058). The first message of the session is the full task: the translation, the first words, the answers, the
   open questions, repeated requests, and the paths of the pictures.
3. The owner works in the app, in Telegram or in the Claude app. Remote Control is on, and the session has the id and
   the title of the task as its name.
4. The task shows what the session does, and its last words (D-044). The owner decides in the app, in Telegram or in the
   session (D-051).
5. The owner selects "Done".

## Stages of the session

| Stage | Small task | Large task |
|---|---|---|
| Research, and questions to the owner | Sonnet | Opus |
| Plan | Sonnet | Opus. The subagent `plan-review` (Opus) looks for faults one time |
| Approval of the plan | Owner | Owner |
| Code | Sonnet | Opus |
| Tests of the change, and a short report | Sonnet | Opus |
| Checks of the repository, each requirement, and a test in a browser if the owner asks for it (D-062) | Sonnet, in a separate session | Sonnet, in a separate session |
| Yes or no for the push | Owner | Owner |

The session starts in the plan mode of Claude Code. This mode refuses a change of a file, except the file of the plan. The
rules of the stages are in the system prompt, so they stay when Claude Code makes a long session shorter. A task is large
when it has 10 results to check or more. The size "medium" is a small task that is important: it gets Opus, without
the review of the plan.

Matricis selects the model, and there is no menu for it (D-049). A task is important when a fault can lose data, show private
data, or break the payment, the sign-in, the permissions or the database, or when people cannot work now. For a chat, the
model that reads it answers this in the same call. For a form, the answers "I cannot use it" and "Immediately" count. The page
shows the model and the reason. The owner can still change the model in the session with `/model`.

The rules are few (D-047). The session decides how it works, also if it starts more subagents. The rules only say that a new
subagent reads the code again. An instruction of the owner in the session is above these rules.

The page shows a stage when there is a proof of it: "Work" starts at the approval of the plan (a hook), and "Check" starts
when the author gives its work to the separate check or the owner starts a check.

If the author left no work record after plan approval, select "Start check" in the app.
In Telegram, open the task from `/tasks`. Select "Start check".
The separate session compares the current files with the requirements. It uses only Read, Glob and Grep.
It cannot test a running product or confirm production data. It does not assign commits to the task.
The owner gets the findings even if the original session is gone. A new work record takes priority.

## The record of the task

The stages above are gates of the owner. They do not say where the work is. The session says this itself (D-052). Before each
end of a turn it writes `tasks/T-xxxx/work.json`: where the task is, what a person must do and how to see that it is done, and
the proof. Matricis shows these words, and it adds only facts that it can see itself:

| The owner sees | From |
|---|---|
| "Next: Owner: Add credits at the provider" | The first open action of the record |
| "Ready to push.", and the button "Push" | Git: the task has a commit that no remote has |
| "Start check" | The task has no record. A separate session checks the current files |
| "Request changes" | Send instructions and the check summary to the author. Return to Work |
| "Run check again" | Repeat a file check or retry a check that stopped with an error |
| "Ask for update" | The original session reviews open actions when there is no commit to push |
| "Nothing is open. Look at the result, then select Done." | A record without an open action, and no commit to push |
| "Done" | The owner confirms the result. A check never closes a task |

After a check, select "Request changes" in the app or Telegram.
In Telegram, reply directly to the question. The bot checks the task number and the check ID.
The bot keeps the result if it cannot send the request.
The app shows the last result under "Previous check and requested changes".
A new work record starts a new check. The old record cannot start it.

"Open again" opens the same session. If Claude Code does not have it any more, a new session starts.

"Done" and "Reject" also stop the session (D-053). The hook that waits for the owner sees that the task is closed. It then
calls `claude stop` for its own session. A session that works ends its turn first. The session stays when:

- the owner writes in the session after "Done"
- a version of Matricis before D-051 opened it, because it does not have the hook
- the owner opened the session in a different program, such as the Claude desktop app
- the daemon does not run. The hook then ends after 5 minutes, and the session stays until the owner stops it.

A session in a window comes from a version before D-058. The hook of such a session still closes its window with Ctrl+C.

"Open again" is also on a closed task. The task is then open again, and the same session continues.

## A session in the background

Claude Code has a service that keeps such sessions (D-058). It starts with the first session, and it stays when the app stops.
`claude agents` lists the sessions, and `claude attach ID` shows one in a terminal. The task shows this command.

| Situation | What Matricis does |
|---|---|
| The owner selects "Open again" | It starts the same session again with `claude respawn`, also when the session runs. The command `claude --resume` makes a copy of a session that did not end fully, and a copy is not the session of the task |
| The new start interrupted a turn or a question | The session waits. The owner writes "continue" |
| Claude Code stopped a session that waits | The report stays in the app and in Telegram. The next message of the owner starts the session again |
| The session is from a window of an older version | The same session continues in the background. If the window is still open, Matricis removes the copy and tells the owner to close the window |
| The owner did not trust the repository | It shows the words of Claude Code: run `claude` one time in the folder and accept |

By default, Claude Code moves a session in the background to a git worktree of its own before the first change of a file, and
such a session can also push its branch without a question. The settings of the session switch the worktree off
(`worktree.bgIsolation`), and the rules for the push stay (`ASK_FIRST`).

Claude Code stops a session that waits for the next message when nobody looks at it for one hour. With little memory, it does
this earlier: on the laptop, after 3 minutes, with about 1 GB of free memory. The hook of the session does not prevent it. A
session that asks a question, shows a plan or asks for a permission does not stop. So Matricis keeps the last report without the
hook. A message for the session waits in the daemon. If the session does not take it in 5 seconds and has no process, the
bot starts the session again (`handoff.wake`). It then waits 45 seconds before it tries again, and it tries 3 times. A start
took up to 20 seconds on the laptop, and `claude agents` does not show the session during a part of it.

"Open again" stops the old process without an event, so the old report stays on the page for some seconds. If the owner
answers this report, the daemon gives the answer to the new start.

Trials on the laptop of the owner, 27 Dec 2026 (Windows, CLI 2.1.358, real Sonnet, an invented task without a code change,
`tools/flow_trial.py`):

| Round | Commit | Result |
|---|---|---|
| 1 | `73b7c1c` | No window. "Open again" failed for a session that ran, and a message did not reach a session that Claude Code stopped |
| 2 | `9e783a8` | 2 of 3 runs passed. One message after "Open again" was lost, and the bot started a stopped session 2 or 3 times |
| 3 | `0aae26e` | 2 of 2 runs finished without a failure. One start for each message |

- In round 3, a message to a stopped session gave a report after 39 and 63 seconds. A new session was ready after 9 to 11
  seconds. The laptop had about 670 MB of free memory at the end of the second run.
- The second run of round 3 has two remarks (`LOOK`). The session said the word, but not in its last text, and the trial
  reads only the last text.
- A test of the daemon proves the repair of the lost message. The real sessions of round 3 did not prove it, because Claude
  Code sent the end event of the old session in both runs.
- The three rounds cost about 2.64 USD at API prices.
- Not tried: a real task through the installed app, the real Telegram, and the Claude app on a telephone.

## The separate check

The author must not judge its own work (D-050). The steps:

1. The author commits its work and writes the record. It also has the folder, the commit before the work, the answers of
   the owner, and a safe command that starts the product. The prompt permits this one file outside the repository.
2. The bot looks for a new file each second. It accepts only a folder and a commit of the repository of the task.
3. The bot starts `claude -p` (Sonnet) in this folder, without a window. The session is new. It gets the task, the answers
   and the first commit, but not the report of the author. It asks no question.
4. The session reads the diff, runs the checks of the repository, and compares each requirement. It uses the changed
   screens in a browser of its own only if the task or an answer of the owner asks for this (D-062).
5. The program makes the state from the parts of the result: "failed" if a check fails, a requirement is not met, or there
   is a fault. The model does not say "passed" itself. "Cannot tell" does not fail the check, but the owner sees it.
6. The first faults go back to the author by themselves. The author repairs the real ones and writes the file again. After
   the second check, or after 60 minutes without a new file, the owner gets the result.

Without a commit, the check is different: it gets the conclusion of the author and its proof, and tries to prove that the
conclusion is wrong. It uses no browser. In the trial, this cost 0.12 to 0.23 USD. A new record with the same notes and
conclusion starts no check.

A new record about the same commit starts no new check while a check runs or after it passed. So a push, or an answer to a
question of the owner, does not cost a second check. After faults, the author can write the same commit again with a note, and
this gets a check.

Limits of the session: auto mode of Claude Code (a classifier examines each command), no `git push` and no `git commit`, no
connector of the owner, 45 minutes, and 5 USD at API prices. The browser is Edge without a window, with an empty profile. It
reaches this computer only, so a page that needs a production server does not load. The tools are `@playwright/mcp`, in a
fixed version from npm. The first use needs the internet. Without Node.js there is no browser, and the check says this.

| Fault | What occurs |
|---|---|
| No quota | The state is "error" with the time. The same session continues after the reset, so it does not run all checks again |
| No auto mode, an error of the program, or the time limit | The state is "error" with the reason. A new file starts a new check |
| The bot stops during a check | The check starts again with the bot |
| The author makes a new commit during a check | The check stops, and a new one starts |
| The files or the commit change during a check | The result says so. A different end of line in a built file does not count |

One check runs at a time, because two copies of a product can need the same port.

A push waits for the check in the app and in Telegram, but not in the session of Claude Code. So the owner can always answer
there (`claude attach ID`, or Code in the Claude app). When "Allow" or "Approve" is gray, the page says why, and what to do.

While the check runs, the first text of the task says that the owner does nothing now, when the check started, the latest
time when it stops, and what comes next. Before 27 Dec 2026 the page showed only the open actions and a disabled button, so
the first real task looked stuck after 4 minutes of a check that worked correctly.

Risks that stay: the server of the product is outside the browser rule. The session gets the instruction to examine the
start command, and auto mode refuses many production changes, but no program proves that a command is safe. The answers of
the owner come through the author, because the bot does not have the questions that the owner answered in the window.

### The first real check

T-0002 on 25 December 2026, on the laptop, with Sonnet. The author had also used the product in a browser, so there are two
numbers for almost the same work. All costs are at API prices. One task is one sample only.

| | In the session of the author | In the separate session |
|---|---|---|
| Parts | Browser only | All checks, 13 requirements, browser |
| Cost | 2.97 USD | 0.98 USD |
| Model calls | 73 | 31 |
| Time | Not measured apart | 12.5 minutes |

The separate check found 10 requirements met and 3 not confirmed. The 3 are about the way of work of the author, which the
diff does not show. It found no fault of the work, and one real fault that was there before. The usage limit stopped it after
7 minutes, and the same session continued after the reset. The author tried some cases that the check did not try, for
example a completed project. A result that names what it did not try is thus important.

## Sonnet or Opus for a small task

The task of I4 was done again on 25 December 2026, with Sonnet 5.6. Both sessions had the same commit, the same text, the
effort high and no stages of D-045. One task is one sample only.

| | Sonnet 5.6 | Opus 5.6 |
|---|---|---|
| Cost at API prices | 1.13 USD | 1.76 USD |
| Working time | 6 min 50 s | 6 min 16 s |
| Checks of the repository | All pass | All pass |
| Requirements | 4 of 5 met, 1 partly met | 5 of 5 met, with 1 new fault after a failed call |

Sonnet did not fully meet an answer of the owner: if the user makes no choice, the app must use the default. Its code asks
the model again and can reach a limit of calls. Sonnet said this in its report. It also changed the start of a different
kind of project and did not report it. Sonnet tested the database better.

Opus also made one new fault and did not report it: after a failed call, a change back to the default is not saved. Few
users get this fault, but each new project gets the faults of Sonnet. The checks of the repository found none of them.

The owner saw this result and selected Sonnet as the default for small tasks. The session of D-045 shows a plan before it
writes code, and this test had no plan. The owner must examine the result of a small task with more care.

## What the task shows

| Hook event | State on the task | Column |
|---|---|---|
| UserPromptSubmit, PreToolUse, PostToolUse, and Stop while a subagent works | Works | In progress |
| Stop, Interrupt, SessionStart | Waits for an answer | Waits for you |
| PreToolUse of a plan | The plan waits for approval. The page shows the plan | Waits for you |
| PreToolUse of a question, Notification of a permission | Asks | Waits for you |
| StopFailure with `rate_limit` | At the usage limit, with the time of the reset in the words of Claude Code | Waits for you |
| StopFailure with a different error | Stopped with an error | Waits for you |
| SessionEnd | The session stopped | Waits for you |

A session that ends by force, for example with the computer, sends no event, and a lost hook sends none. After 10 minutes without an event, a
task that works goes to "Waits for you" with the text "No sign from Claude Code for 12 minutes. If it does not
continue, select Open again." The
same is true for a session that never sent an event. Claude Code stops most commands after 10 minutes or less, so a longer
time is not usual. The next event makes the task normal again.

While a task is in a session, the page asks for the state each second. Before, it asked each 5 seconds. Nine events on
Linux came to the page after 0.5 s (median, longest 0.9 s). With the old page it was 3.9 s (longest 4.3 s). The daemon used
less than 1 % of one processor core for the two pages together. These are not times of the laptop.

Limit: a session that starts again with `/clear` has a new id, and the task does not follow it.

## The owner decides in the app or in Telegram

These items come to the page of the task and to Telegram. The first three are also in "All questions".

| Item | What the owner can do |
|---|---|
| Question of the session | Select or write an answer for each question |
| Plan | Approve, or say what to change. The approval turns on auto mode, so the session does not ask about each file |
| Permission | Allow the command, or refuse it with a reason |
| Report at the end of a turn | Send the next message, or "Push" if git has a commit of the task |

The dialog of Claude Code stays open at the same time, also on the phone. The first answer counts, and the other places close.

A push needs two decisions: "Push" after the report, and "Allow" for the exact command. The rules of the session file
(`permissions.ask`) make Claude Code ask before each `git push` and `gh pr merge`, also in auto mode. The owner sees the
result of the separate check first. While this check runs, Matricis does not let the owner allow a push. A different spelling
of the command can miss the rule. Then only the text rules and auto mode of Claude Code protect the push.

An answer shows as sent at once. When it does not arrive, the form comes back with the same words: after 8 seconds in the app,
and after 20 seconds in Telegram. A message for a session that stopped starts it again. If this fails, the page and Telegram show it, and the session
gets it after "Open again".

How a message comes into an idle session: a hook that waits in the background ends with code 2, and this starts a new turn.
Claude Code marks this text as not from the user. So the text only tells the session to ask "Which message waits for me in
Matricis?" with its question tool, and the hook answers this question with the words of the owner.

Who can decide: the way of an order is page or Telegram, process of the app, bot, `intake.db`, daemon, hook. An agent can
read the token of the daemon and can write `intake.db`. So the bot signs each order with a key that the app makes at each
start. The key is in no file. This does not stop a program that clicks in the window of the app, or that reads the memory of
a process, because all programs run in one Windows account.

Tried on Linux with Claude Code 2.1.358, a stand-in for the model and a stand-in for Telegram: answer, change and approval
of a plan, report, push, refusal, an answer in the window first, an error of the API, and a message at the moment when the window
closes. Each decision was in the session in less than 1 s. Two orders with a false signature had no effect. The first version of
the answers (D-048) worked one time on Windows with a real model. `tools/flow_trial.py` does the flow again.

Tried on Windows with a real model (Sonnet, 2026-12-25), apart from the installed app: the answer, the change of the plan, the
approval, the report, the message "Push" and the refusal of the push worked, each after 2 s to 9 s. After the refusal, the
session took a second "Push" for a repeat of the first one, and did nothing. So the text of "Push" and the rules of the session
now say that each message is a new decision.

Limits:

- When Claude Code cannot reach the safety check of auto mode, it asks in the session only. No hook runs for this dialog. Use the
  Claude app or `claude attach` for it.
- A question that Claude writes as normal text is in the report. The owner answers it with the next message.
- A session that was opened before this version gets the hooks after "Open again".
- The plan, the commands and the report go through the servers of Telegram when the owner connected it.
- After a new start of the app, an order that did not arrive yet does not count, because the key is new.

## What the session gets

- The settings and the permissions of the owner, and no limit of cost. Matricis sets the model, the plan mode for the start,
  and the rules of the stages (D-045).
- The folder `tasks/T-xxxx` in the data folder of the bot, for the pictures and `task.md`.
- The rules of the system prompt: ask where to work if the folder has old code or other changes, ask about unclear points,
  show a plan and wait for the approval, run the tests of the change, keep the record `work.json`, and do not push and do not change
  production before the owner agrees.
- In the first message: the words of the requester are data, and the language of code and commits is ASD-STE100.
- If a different task of the same repository is in a session, the first message names it.

## Cost

These are the parts of the test in I4 at API prices. They are not a new measurement.

| Part | Cost |
|---|---|
| Read the messages (Sonnet) | 0.03 USD |
| Translate the task (Sonnet). Since D-056 this is a part of the intake | 0.06 USD |
| Read the code at intake | 0 USD. It was 0.44 USD, and this step is gone |
| The session | The same as a session that the owner opens |

Thus a task through Matricis costs about 0.09 USD more than the same text in a session, and not less. It can save money
only when a question at intake prevents wrong work. No test shows this yet.

## Tasks with an old plan

At the first start, the bot opens each task again that has a plan without an end. The answers of the owner and the open
questions stay. The session gets the path of the old plan. If an old build made a commit, the session gets its place.

## Limits

- The session runs on the computer that runs the bot. A new start of the computer stops it. Then select "Open again".
- Claude Code calls sessions in the background a research preview.
- The session works in the folder of the owner, and not in a copy. Two tasks of one repository at the same time share the
  files, the branch and the results of the tests. The second session gets the number of the first task, and can ask for a
  worktree. The first session does not get a message. Matricis stops a write only when the other session changed the same
  file. A worktree does not change this rule: the write stops also there, until the other session ends or its claim ends.
- Claude Code must be signed in, and the owner must trust the repository one time by hand. Claude Code
  keeps this answer for the repository. Matricis does not give this answer, because the files of a trusted repository can
  run commands.
- The files of a task are not in the repository. The session gets a rule to read them (`--allowedTools`). The first
  version used `--add-dir`. Claude Code 2.1.326 and later then asks for trust again at each start.
- The plan and the last words are in the memory of the daemon only. After a new start of the app, the page shows them again
  only when the session shows a new plan or writes again.
- The stages were tried on Linux with Claude Code 2.1.358 and a stand-in for the model. Not tried: a real model with these
  rules, and the cost of the two subagents.
- Remote Control needs a sign-in with a Claude plan. Without it, the session works, but the phone does not show the session.
- Tried on the laptop with release v0.1.49 (25 December 2026): the window opens in the correct repository and the phone
  shows the session. The rule to read the files was tried on Linux with Claude Code 2.1.358 and a stand-in for the model.
  It is not tried on Windows.
