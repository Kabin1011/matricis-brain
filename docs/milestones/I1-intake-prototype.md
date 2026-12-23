# I1: intake prototype

Date: 22 December 2026. State: prototype. On 23 December 2026 the owner selected the Telegram bot for the next 10 real chats.

## Purpose

Work arrives as short chat messages and screenshots, not as tickets.
The prototype changes such a chat into draft tasks. The owner approves, edits or rejects each draft on the phone.
It writes a task file only after the approval. It starts no agent and changes no code.

## How it works

1. The owner sends screenshots or text to a private Telegram bot, or gives files to the command line.
2. Step "extract" copies the chat and writes one draft for each request. It has no tools.
3. Step "ground" reads one commit of the target repository with Read, Grep and Glob only.
4. The program checks the result. Each draft must cite a message that exists. Each path must exist.
   The program lists each message that no draft uses. It reads the branch names from the remote repository.
5. The owner gets one card for each draft.

The two model steps run as `claude -p` with the plan sign-in. No API key is necessary.
The data stays in `%USERPROFILE%\.matricis\intake`.

## Live test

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

## Run

    python -m unittest discover -s proto/intake/tests
    python proto/intake/intake.py --help
    python proto/intake/intake.py bot --repo <path> --skip <build output>

The first start of the bot asks for the token and pairs one Telegram account with a code.
