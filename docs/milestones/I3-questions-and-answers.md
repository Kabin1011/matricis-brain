# I3. Ask the bot, and act on each task

Status: 2026-12-24. Decisions D-034 and D-035.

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
| Types a question, or uses `/ask` or **Ask Claude** | Answers in a few seconds. For a question about code, it reads one commit and names the places. |
| Selects **Web research** below an answer | Starts research (D-030). |

The window of the app has the same functions: "Ask Claude" in the sidebar, and a form for the questions of a task.

## Structure

- `board.py` gives the state of all work from the store. The phone, the app and the model get the same state.
- `questions.py` keeps the answers until the owner sends them, and writes them as one note for the task or the plan.
  A question has the fields `text`, `why`, `options`, `send` (for the requester) and `blocking`. The bot writes the open
  questions of an older version again one time.
- `talk.py` answers. It has its own thread, store and agents, so an answer comes also during a build.
  - Step 1 (`talk`, Haiku) gets the state of the work and has no tools. It answers, or it says "code", "web" or "work".
  - Step 2 (`look`, Sonnet) reads an exported commit with read-only tools. It gets the last commits, the branches and the
    pull requests as text. The program removes each place that does not exist.
- `desk.py` decides what a typed text is, with fixed rules and without a model:
  1. A forwarded message, a picture and a long text are always work.
  2. A reply to a question is its answer. A reply to an answer continues the talk.
  3. A short text that looks like a question goes to step 1. Step 1 can say that it is work. Then the usual question comes.
  Each answer to a typed text has the button "Not a question. Make a task", and the inbox question has "Ask Claude".
- The app gives a question to the bot as the order `ask`. The bot takes it directly from its input, and not after its present job.

## Rules

- An answer changes nothing. The program does no action from the text of the model. It only makes buttons for tasks that exist.
- The questions and the answers stay in `intake.db` on the computer of the owner. They are not in the event log.
- A question about the web goes out only after the owner selects the button.

<!--LIVE-->

## Limits

- A message of the requester that the owner pastes as typed text can look like a question. Step 1 decides, and it can be wrong.
- The bot does not run `git fetch`. The answer names the commit, and says when GitHub has a newer one.
- The answers of the agents to the owner are in Vietnamese or in the language of the question.
