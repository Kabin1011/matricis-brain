# I6: Forms with files, in the page and in the app

Date: 26 December 2026. Decision: D-056. Code: `proto/intake/forms.json`, `form.js`, `form.html`, `forms.py`, and the dialog
"New request" in `crates/matricisd/ui/tasks.html`.

## Reason

The requester could not add a file to a form. The app had one text box only. The labels were in Vietnamese, and a task stayed
in Vietnamese until "Open in Claude Code".

## Flow

| Start | Without files | With files |
|---|---|---|
| Web page | The requester copies one text message and pastes it in the usual chat | The requester downloads one package (`.zip`) and sends it in the usual chat |
| Then | The owner forwards the message to the bot | The owner forwards the package to the bot |
| App | "New request", "Start" | The same. The app process gives the package to the bot |

- The two forms have a field "Links and files". It takes links, files and pictures from the clipboard.
- The owner can also reply to the card of a task with a picture or a file. The bot adds it to the task.
- The bot reads the package and does not run a file. The session gets the files in the folder of the task, with safe names.
- `forms.json` holds the fields one time. The page, the app and the bot read it.
- The bot still reads forms with the old Vietnamese labels.

## Language

1. The requester writes in Vietnamese or in English. The selected options need no translation.
2. For a form, one call translates the typed values. For a chat, the call that reads the chat writes English.
3. The program checks the result. A fault starts one more call.
4. The exact words of the requester stay below the task. They decide when the meaning is different.
5. A correction of one field translates this field only.
6. The answers and notes of the owner get their translation when the session opens.

The program checks these items: sentences of more than 25 words, some verb forms, contractions, some words that are not
approved, letters that are not English, and lost numbers, names or negatives. It does not check the full dictionary of the
standard, because the dictionary has a copyright. Thus the check is not a certificate.

One translation cost 0.06 USD at API prices in an earlier measurement of one task (I5). The call was at "Open in Claude Code"
before, and is at the intake now. A task that the owner rejects thus also has this cost.

## The page

`.github/workflows/forms-page.yml` publishes the page at <https://kabin1011.github.io/matricis-brain/> after each change on
`main`. The owner must turn on GitHub Pages one time: Settings, Pages, Source, "GitHub Actions". The page has no private data
and sends nothing. `form_url` in `bot.json` has priority over this address.

## Limits

- All files of a form have 19 MB together or less, because a bot gets 20 MB or less from Telegram.
- The text and the files are together only in the package. If the requester sends the text and the files as different
  messages, the owner must forward all of them. The bot gives the files to the form before them.
- A model can translate a sentence incorrectly. The owner sees the task before the session opens.

## Tests

- The unit tests of the bot use a simulated translation.
- A trial in Chromium used the page (copy, select, paste, a file that is too large, download, a width of 375 px) and the app
  dialog with the real daemon and the real bot. The process of the Windows app and the translation were simulated.
- Not tried: a large package in the Windows app, Telegram, a phone, and a translation with a real model.
