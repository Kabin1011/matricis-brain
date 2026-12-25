# I3. Ask the bot, and act on each task

Status: 2026-12-24. Decisions D-034, D-035 and D-037.

## Problem

The owner used the bot in one direction only: a message became a task. Data from the owner's laptop, read only:

- 4 tasks waited for 39 hours. They had 7 open questions and no answer.
- The list of tasks was behind the command `/viec`. Its buttons had an id only, and no name and no action.
- The owner could not answer a question with a button. The questions had the tone of the chat, because the owner had to send
  them to the requester. Thus the owner did not understand them as questions for the owner.
- A typed question became an item of the inbox, and then a task.

## Result

| Owner | Bot |
|---|---|
| Selects **Tasks** below the text box, or sends `/tasks` | Lists the tasks: first the ones that need the owner, then the running ones, then the ones that ended in the last 7 days. Each button has the next action, the id and the title. |
| Selects a task | Sends its card with all actions. |
| Selects **Answer 3 questions** on a card | Shows one question at a time, with ready answers, "Type answer", "You decide" and "Ask requester". |
| Sends the answers | Changes the task or the plan one time, with all answers. It can then start the research and the plan. |
| Selects **All 7 questions in one list** below `/tasks`, or asks for the list in own words | Sends all open questions of all tasks as plain text that the owner can copy. Each question has a number and its ready answers. |
| Sends one reply, for example the words of the boss, or "1a 2b" | Puts each part below its question and shows all answers. The owner changes an answer, or sends all of them to the tasks with one button. |
| Types a question, or selects **Ask Claude** below a new message | Answers in a few seconds. For a question about code, it reads one commit and names the places. |
| Selects **Web research** below an answer | Starts research (D-030). |

The window of the app has the same functions: "Ask Claude" in the sidebar, a form for the questions of a task, and
"All questions" with the list, one field for the reply, and the answers of all tasks.

## Structure

- `board.py` gives the state of all work from the store. The phone, the app and the model get the same state.
- `questions.py` keeps the answers until the owner sends them, and writes them as one note for the task or the plan.
  A question has the fields `text`, `why`, `options`, `send` (for the requester) and `blocking`. The bot writes the open
  questions of an older version again one time.
- `gather.py` makes the list of all questions. A question keeps its number until it is closed, because the reply can come a day
  later. The step `match` (Sonnet) puts a reply below the questions. The program drops an answer when its quote is not in the
  message, and shows it as "not used". A reply such as "1a 2b" needs no model.
- `talk.py` answers. It has its own thread, store and agents, so an answer comes also during a build.
  - Step 1 (`talk`, Haiku) gets the state of the work and has no tools. It answers, or it says "code", "web" or "work".
  - Step 2 (`look`, Sonnet) reads an exported commit with read-only tools. It gets the last commits, the branches and the
    pull requests as text. The program removes each place that does not exist.
- `desk.py` decides what a typed text is, with fixed rules and without a model:
  1. A forwarded message, a picture and a long text are always work.
  2. A reply to a question is its answer. A reply to an answer continues the talk.
  3. A short text that names one open task goes to step 1. The answer has a button that changes the task with this text.
  4. A short text that looks like a question goes to step 1. Step 1 can say that it is work. Then the usual question comes.
  Each answer to a typed text has the button "Not a question. Make a task", and the inbox question has "Ask Claude".
- The app gives a question to the bot as the order `ask`. The bot takes it directly from its input, and not after its present job.

## Commands

The bot has two commands, `/tasks` and `/help` (D-038). The names before that, for example `/ask` and `/research`, get a short
answer and make no work. The table shows how to do the same work now.

| Before | Now |
|---|---|
| `/ask` and the button "Ask Claude" below the text box | Type the question. |
| `/research`, `/notion` | Send the text, then select "Web research" or "Update Notion". |
| `/notion nhớ: ...` | Send `nhớ: ...`, then select "Update Notion". |
| `/forms` | `/help`, then "Forms for requester". |
| `/repos` | "Repositories" in the window. The message about a new repository has a button that hides it. |
| `/compare` | The bot compares new tasks without a command. |
| `/read` | The bot asks what a new message is for. |

Limit: with only one repository, the bot asks no question about a new message. "Web research" and "Update Notion" for a new
message are then only in the window.

## Rules

- An answer changes nothing. The program does no action from the text of the model. It only makes buttons for tasks that exist.
- The questions and the answers stay in `intake.db` on the computer of the owner. They are not in the event log.
- A question about the web goes out only after the owner selects the button.

## Tests

- 35 new tests with fake models and a local copy of the Bot API over real HTTP. A browser test used the real daemon and bot.
- Two live runs on the owner's laptop used the real Claude Code, a copy of the store, and the three real repositories. Nothing
  was changed. Each run rewrote the 7 old questions of 4 tasks, and answered 15 invented messages.

| Live run | Haiku first | Sonnet first |
|---|---|---|
| Questions of 4 tasks rewritten with ready answers | 7 of 7 | 7 of 7 |
| Messages in the correct group (question, code, web, work) | 14 of 15 | 15 of 15 |
| Time of an answer from the state of the work | 6.6 to 10.2 s | 4.5 to 6.7 s |
| Time of an answer from code | 16.5 to 20.3 s | 15.2 to 19.4 s |
| Cost of one answer from the state, at API prices | 0.002 USD | 0.03 USD |

The runs found four faults, which are repaired: the local copy of a repository was three weeks old, so an answer was not
useful; "approve T-0003" went to the inbox as new work; an answer did not name the button; one question used the words
of the chat. Haiku stays first, because the limit of the plan is the cost that counts.

A third live run after these repairs used 9 messages. The questions about code used the newest commit, and each answer named
the correct button. All branches and refs of the owner's repositories stayed the same. It found one more fault: the answer said that a
task has no button "Reject". The model now gets the real button names of each card. A fourth live run confirmed this repair.

A fifth live run used the list and 5 invented replies, with 7 real questions of 4 tasks. Nothing was changed. The request in own words
gave the list in 2 of 2 cases, and a similar text that was work went to the inbox. No answer went to a wrong question, and "OK, do
it" answered nothing. Sonnet took 4 to 8 s and 0.014 to 0.021 USD for each reply. Haiku found the same questions for 0.001 USD, but it
added words to two answers, so Sonnet stays first. Limit: "the rest is up to you" answered only the questions of the same task. The
card shows the numbers of the questions that have no answer.

## Sent answers (D-039)

The bot does one job at a time, and a new plan can take some minutes. During this time the app shows the answers as sent.
`questions.py` keeps the marks in the setting `sent`. The thread that reads the orders of the app makes them, so an order that
waits also has its mark. A new start of the bot removes the marks, because the orders that waited are lost.

## Limits

- When an answer waits for quota, the app shows its question as open again. Use "Continue" on the task. Do not send the answer again.

- A message of the requester that the owner pastes as typed text can look like a question. Step 1 decides, and it can be wrong.
- The answer about code is about the newest commit of one branch. The bot gets it into a repository of its own
  (`intake/mirror`), so the copy of the owner does not change. Without a connection, the answer says that the commit can be old.
- The answers of the agents to the owner are in Vietnamese or in the language of the question.
