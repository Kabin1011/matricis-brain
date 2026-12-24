# I2: work away from the computer

Date: 23 December 2026. State: built and tested, not used for real work yet.

## Request

The owner asked for research on real use: "I am outside, my boss texts me about a bug, tells me to implement new
features, or wants research on a topic, or a task needs an update in Notion". Then the app must become smoother.

## Evidence

1. The store on the owner's laptop, 23 December 2026. Four different requests waited for about 24 hours.
   None had an approval, and none had a plan. Two of them had questions that only the requester can answer.
   Thus the work did not stop in a model step. It stopped between the bot, the owner and the requester.
2. A walk through the code for each story. The table shows the result.
3. Published studies. Developers use the steps to reproduce most, and incomplete information is the most frequent
   problem (Bettenburg and others, "What Makes a Good Bug Report?", 2008). For coding agents, the expected and the
   seen behaviour and the names of files help most, and long reports do not help (arXiv 2607.07593).
   The forms and the intake step ask for these fields already, so they stay the same.
4. Reports of persons who control agents from a phone. They agree on four points: use a chat with buttons and not a
   terminal, answer a question about the state at once, confirm each action that cannot be undone, and make a
   sound only for a result. These are personal reports, not measurements.

| Story | What stopped the owner before | Now |
|---|---|---|
| A bug from the requester | No answer for 45 s. During a plan or a build, no answer at all, for many minutes. | The bot asks at once what the messages are for, also during long work. |
| A bug, second part | A button that the owner pressed during long work was lost. Telegram gives an error for a late answer, and the bot stopped at this error before it did the action. | The bot confirms the button at once, and does the action after its present work. |
| A bug, third part | The answer of the requester became a new task. | The question has a button for each task that waits for an answer. The task keeps the exact words and the pictures. |
| A new feature | After the build there was a branch only. No pull request, and no text for the requester. | One button pushes and opens a draft pull request. One button gives a message for the requester to copy. |
| Research | Not possible. | `/tim` or the button "Tìm hiểu trên web". The result has checked sources, and can become a task or a page. |
| Notion | Not possible. | `/notion` or the button "Cập nhật Notion". The bot shows each change, and writes after the approval. |
| All | Eight messages with sound for one plan and its build. No answer for a voice message, a video or a PDF. No way to see the state. | One silent message shows the steps. The bot says what it cannot read. `/viec` shows the state and a button for each card that waits. |

The laptop needs no change for this. On mains power it does not sleep, also with the lid closed.

## Design

- `desk.py`, the front desk, runs in the thread that waits for Telegram. It uses the store and prepared texts only.
  It uses no model and no repository. A different thread does all work, one job after the other.
- `errands.py` holds work without a change of code. An errand has the number `R-0001` (research) or `N-0001` (Notion).
  It has the same life as a task: the owner starts it, and it can wait for quota, fail and start again.
- The window of the app has the same functions: a row and a detail view for each errand, and the kinds "Web research" and
  "Notion" in the window "New request".

### Research

- The call can use WebSearch and WebFetch. It gets no file, no code and no connector. A page with hidden
  instructions can thus not send private data of the computer to other people. The question itself stays a risk:
  the model writes the search words. The prompt forbids names of persons and of private projects.
- The program reads the list of tool calls, and gives each source one of four marks: the quote is in the text of the
  page, the page was opened but the quote is not there, seen in a search result only, or not confirmed.
  WebFetch can give a short version of the page that a small model made. Thus the mark finds an invented source, but it
  is not a full proof of the words, and it does not prove that the conclusion is correct.

### Changes in Notion

The bot uses the Notion connector of the owner's Claude account. It has no token of Notion.

1. The step that prepares can use seven tools that read. The write tools are visible, but Claude Code refuses them. The
   program takes the input of the refused calls as the proposal. Thus the card shows the real input, not a description.
2. The program removes a proposal when the step did not read its target, or when the command can delete content.
3. After the approval, a second call gets the write tools of the approved changes only. A hook
   (`notion_guard.py`) permits each approved change one time, and puts the approved input in the place of the input from the
   model. When the hook has an error, Claude Code stops the call.
4. When the connection breaks after a call, the card says "sent, result not known". The bot does not send it again.

A new page needs a place, and the place is the choice of the owner:

- The model copies the words that name the place. The program looks for these words in the request, in the later answers of
  the owner, and in the note about the workspace. When they are not there, the program removes the proposal and asks.
  Thus the rule does not depend on the model. A report that the bot itself made cannot name a place.
  The model can also forget to copy the words. Then the name of the place from Notion must be in the text of the owner.
- The program puts back the first words of a name when the model left them out ("Matricis" for "thử Matricis").
- The question has one button for each place that can fit, and one for a private page. A text answer is also possible.
- The card shows the name of the place from the results of Notion, not from the words of the model.
- After the write, a button on the card opens the page.

## Tests

- 188 tests of the bot pass, 56 of them new. They use fake models and a local copy of the Bot API over real HTTP.
- A test in a browser used the real daemon, the real bot without Telegram, and prepared answers of the models:
  research from the inbox, a new request for Notion, the approval, an error and a rejection.
- A live test on the owner's laptop used the real Claude Code and the real Notion connector. No page changed.

| Live request | Time | Cost at API prices | Result |
|---|---|---|---|
| Compare the card fees of two payment services | 57 s | 0.14 USD | 5 of 5 quotes are in the text of the pages |
| Make a new page | 8 s | 0.14 USD | 1 correct change |
| Close one task in a database | 23 s | 0.25 USD | 1 correct change, with the exact name of the option |
| Change a page that does not exist | 7 s | 0.14 USD | No change, and a question |
| A second question for research | 36 s | 0.06 USD | 8 of 8 quotes are in the text of the pages |
| The hook with one approved call | - | 0.002 USD | The first call ran, the second was refused |
| The hook with a broken list, and without a list | - | 0.002 USD | All calls refused |

A second run gave eight requests for Notion to Haiku and to Sonnet. A separate session read the database and judged the results.

| | Haiku | Sonnet |
|---|---|---|
| Correct proposals | 4 of 4 | 4 of 4 |
| Correct questions in place of a guess | 4 of 4, one of them weak | 4 of 4 |
| Mean cost at API prices | 0.007 USD | 0.070 USD |
| Mean time | 13.5 s | 13.1 s |

Haiku now does this step first. Most questions asked for the database, so the owner can keep a note one time:
`/notion nhớ: my tasks are in the database X`. Each request ran one time, so this comparison is a hint and not a proof.

A third run tested the place of a new page: 23 requests with Haiku and the real workspace, in two rounds. Nothing was written.
In the second round, 13 of 13 requests gave the correct place or the correct question, in 4 to 12 s and for less than
0.01 USD each. In 2 of 13 the title lost its first word, so the program now repairs this.

Since D-038, the bot has only the commands `/tasks` and `/help`. The buttons "Web research" and "Update Notion" below a new
message do the work of `/tim` and `/notion`. For the note, send `nhớ: ...` and select "Update Notion".

## Limits

- The owner approved the first real write on 2026-12-24, with version 0.1.13. The page was correct in Notion, but the owner
  could not find it: the link was behind one word, and nobody had asked for the place. The title also lost one word.
  The rules for the place come from this test.
- The program proves that the owner named a place. It does not prove that the model found the correct one. The card shows it.
- The new buttons were not used on a phone with the real Telegram.
- The bot still does one job at a time. It answers at once, but a second task waits.
- The bot cannot read voice messages. The microphone key of the phone keyboard gives text.
- The number of 10 real chats (see I1) is still the measure for the usefulness.
