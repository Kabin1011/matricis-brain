# I1: intake prototype

Date: 22 December 2026. State: prototype. On 23 December 2026 the owner selected the Telegram bot for the next 10 real chats.

**Changed by D-043 (25 December 2026):** intake does not read the code, and the bot makes no plan and changes no code.
The parts below about "ground", Research, Plan and Implement are history. See `I5-hand-over-to-claude-code.md`.

## Purpose

Work arrives as short chat messages and screenshots, not as tickets.
The prototype changes such a chat into draft tasks. The owner approves, edits or rejects each draft on the phone.
It writes a task file only after the approval. It changes code only after a second approval, of the plan.

## How it works

1. The owner sends screenshots or text to a private Telegram bot, or gives files to the command line.
2. Step "extract" copies the chat and writes one draft for each request. It has no tools.
3. Step "ground" reads one commit of the target repository with Read, Grep and Glob only.
4. The program checks the result. Each draft must cite a message that exists. Each path must exist.
   The program lists each message that no draft uses. It reads the branch names from the remote repository.
5. The owner gets one card for each draft.

The two model steps run as `claude -p` with the plan sign-in. No API key is necessary.
The data stays in `%USERPROFILE%\.matricis\intake`.

## Forms

The forms have attachments and English labels since 26 December 2026. See `I6-forms-with-files.md`. This section is the first version.

On 23 December 2026 the owner asked for forms, so that the tool does not guess. There are two forms:
bug report and change proposal. `proto/intake/forms.py` holds the fields.

1. The requester opens a web page, selects a form, fills in the fields and copies one text message.
   The requester pastes the message in the usual chat. The page sends no data and needs no account of its own.
   The bot command `/mau` also gives the empty forms as text.
2. The owner forwards the message and the screenshots to the bot.
3. The program reads the fields. No model reads or changes the words of the form.
4. When a mandatory field is empty, the owner cannot continue with the draft.
   The card names the empty fields. The owner replies with `Label: text`.

| Form | Mandatory fields | Optional fields |
|---|---|---|
| Bug report | summary, time with UTC offset, page or link, environment, steps, actual result, expected result, frequency, severity | device, browser, account, notes |
| Change proposal | summary, page or link, current state, wanted state, reason, done when, what must not change, priority | deadline, related branch or document, notes |

Informal chat still works. It uses the two steps "extract" and "ground". The card and the task file keep
possible causes apart from facts, with the words "not proven".

## Research, Plan, Implement

The owner asked for this sequence on 23 December 2026, with one condition: the bot must not start the work alone.
`proto/intake/rpi.py` holds the steps.

| Step | Start | Tools of the model | Result |
|---|---|---|---|
| Research | The owner presses the button under a task | Read, Grep, Glob | How the code works now. Each cause is proven by the code, possible, or ruled out. |
| Plan | After the research, with an empty context | Read, Grep, Glob | Requirements, steps, tests, risks and questions. The bot sends a card and a file. |
| Review | After the plan, with an empty context | Read, Grep, Glob | Faults with a file and a line. A serious fault gives one new version of the plan. |
| Implement | The owner approves the plan | Read, Grep, Glob, Edit, Write | One commit on a new branch in a separate folder, and a report. |
| Push | The owner presses a third button | None | The branch on the remote repository. No pull request and no merge. |

- A blocking question in the plan removes the approval button. The owner replies to the card, and the bot makes a new plan.
- The program checks that each requirement has a step and a test, and that each path of the research exists.
- The program also checks that each requirement quotes true words of the task, and that a step names files and not folders.
- The model cannot run commands. The program runs the commands from `--setup`, `--generate` and `--check`. The owner
  sets them. The commit includes files from `--generate`. It does not include files that a setup or a check makes.
  A build without a check command does not start.
  When a check fails, the model gets the output and repairs the code, two times or fewer.
- The report comes from git and from the checks: files outside the plan, planned files without a change, deleted files,
  and failed checks. The push button appears only when all checks pass.
- The build uses its own repository in the data folder. It does not change the repository of the owner.
- After a crash the bot tells the owner that the build stopped. It does not start the build again.

Limits: a check runs code that the model wrote, with the rights of the owner's account. The bot does one job at a time.
The steps for simulated user behaviour and for a drift report after the merge do not exist yet.

Live tests on 23 December 2026 used one filled bug form about a private repository. The model was Sonnet.
A separate session compared each plan with the code. It did not run the product.

| Run | Change before the run | Time | Cost at API prices | Main cause | Judgement of the plan |
|---|---|---|---|---|---|
| 1 | None | 77 s | 0.24 USD | Correct | A generated file is missing, a quote is invented, and a rule conflict does not block. |
| 2 | Checks of quotes and paths, better instructions | 70 s | 0.28 USD | Correct | The repair breaks a button on the same screen. |
| 3 | The review step | 149 s | 0.58 USD | Correct | The plan repairs the fault. One effect on another client is not named. |

The review step also got the plan of run 2 alone. It found the broken button. It also reported one false problem.
All runs used the same form, so they show that the repairs work. They are not independent tests.
The second version of a plan gets no second review. The owner ran the build step on a sample repository on 23 December 2026. The check passed, and the commit
has two planned files only. The build step has no live test on a large repository yet.

## Task page in the dashboard

On 23 December 2026 the owner asked to see the process in Matricis, and selected a page that only shows the tasks.
`/ui` has four columns: waits for you, works now, ready to push, and pushed or closed. A selected task shows its
step, the questions, the warnings, the plan, the result of the checks, the time and the cost.

- The daemon reads `intake.db` with read-only access (`crates/matricisd/src/tasks.rs`). It needs no change in the bot.
- The bot keeps no record of a research or plan step that runs now. Until the plan is ready, the task stays in
  "waits for you" with the text "No plan yet".
- A second build of the same plan replaces the first result. The cost then does not include the first build.
- The page has no overlap warning. That needs the hook events to be reliable first.

## Live test of the chat steps

The test used two real screenshots and a private repository with about 1,100 files. The model was Sonnet.
The author wrote 15 expected results before the first run.

| Measure | Run 1 | Run 2, after the repairs |
|---|---|---|
| Requests found, of 4 | 4 | 4 |
| Expected results from the chat, of 8 | 7 | 7 |
| Expected results from the code, of 7 | 4 | 6 |
| Time | 84 s | 70 s |
| Cost at API prices | 0.28 USD | 0.24 USD |

Run 2 used the same screenshots, so it shows that the repairs work. It is not a second independent test.

## Known faults

- The code step did not find that a part of the wanted function exists already. This occurred in both runs.
- The extract step gave one phrase with two meanings as a fact. This occurred in both runs.
- The code step named build output as a separate copy of the source. The option `--skip` removes such folders.
  A third live run with this option, on 23 December 2026, named no build output.
- The third run read a small product name in a screenshot incorrectly. Send a screenshot as a file, not as a photo,
  because Telegram makes photos smaller. Check names before you approve a draft.
- Three runs gave three different code locations for the cause of one request. Check a cause before you repair it.
- The first version ignored a note that the owner wrote on a picture. The bot now answers such a note.

The bot ran against Telegram for the first time on 23 December 2026. It got five pictures from the phone,
and it sent four cards 65 seconds after the last picture.

## Repeated requests

On 23 December 2026 the owner saw the same task two times. The bot had read one chat two times, with different
pictures. The hashes of the pictures and the titles were different.

- Before the code step, one model call without tools compares new requests with the open tasks. It compares the
  meaning, because a form in Vietnamese and a draft in English share almost no words.
- A certain repeat is joined to the first task. The code step does not run for it. The bot sends one message with the
  reason, the new facts and a button to split it. The plan step gets the words of all joined requests.
- A possible repeat stays a separate task. Its card names the other task and has a button to join them.
- The bot also compares all open tasks with each other, when one of them was not compared yet. This includes the
  tasks with a plan. It sends a message only for a result. After an error it tries again in 30 minutes.
- Two tasks that both have a plan are never joined. The bot only tells the owner.
- The command `/trung` starts this compare now. The bot does not join two tasks again after the owner split them.
- A task with a plan always stays, and other tasks join it. Rejected and pushed tasks are not compared.
- When the compare fails, the new drafts stay and the bot tells the owner.

## Run

    python -m unittest discover -s proto/intake/tests
    python proto/intake/intake.py --help
    python proto/intake/intake.py form form.html
    python proto/intake/intake.py bot --repo <path> --skip <build output> --form-url <link to the page> \
        --setup "npm ci" --check "npm test"

The command `connect` asks for the token and pairs one Telegram account with a code. In the app, it is "Connect Telegram" in
the menu of the icon. The app then runs the command `service`, which reads `bot.json` in the data folder.
