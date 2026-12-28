# I7: Submit the form to Telegram

Date: 28 December 2026. Decision: D-060. Code: `proto/receiver`, `proto/intake/form.html`, `_submitted` in
`proto/intake/telegram.py`.

## Flow

1. The requester opens the private link, fills in the form, adds files and selects "Submit".
2. The page sends one package (`.zip`) to the receiver. The receiver sends it to the owner in Telegram.
3. The owner sees the type and the summary, then the start of the form, the package, and the buttons "Accept" and "Reject".
4. "Accept" puts the form in the inbox. The bot asks for the repository, and the usual intake starts. "Reject" makes no task.

| Case | Result |
|---|---|
| The computer of the owner is off | The message comes to the phone. The bot uses the button when it runs again, if this is in 24 hours. After that, press again |
| Telegram or the receiver does not work | The page says "Not sent" and keeps the form. The requester can try again, or send the package in the chat |
| The code is not correct | The page says that the link is not valid now |
| The owner presses "Accept" two times | One task |
| Telegram does not give an old message to the bot | The bot asks the owner to forward the message |

## Set up the receiver

The owner needs a free account at Cloudflare. Do these steps in `proto/receiver`:

    npx wrangler login
    npx wrangler deploy
    npx wrangler secret put BOT_TOKEN
    npx wrangler secret put OWNER
    npx wrangler secret put CODE

1. `BOT_TOKEN` and `OWNER` are in the connection file of the bot, in `%USERPROFILE%\.matricis\intake`.
2. `CODE` is a random text of 32 letters and digits. Do not use a word.
3. Write the address of the receiver in `RECEIVER` in `proto/intake/forms.py`. The address is not a secret.
4. Write the private link in `form_url` in `bot.json`: the address of the page, then `#`, then the code. Start the bot again.

If a wrong person gets the link, set a new `CODE` and a new `form_url`.

## Limits

- A package has 19 MB or less, because a bot gets 20 MB or less from Telegram.
- The free plan permits 100,000 requests in one day. If a limit stops the receiver, the page says "Not sent".
- There is no limit for the number of forms from one person with the link.
- When an answer of the receiver is lost, the page says "Not sent", but the owner can have the form. A second try then gives two
  messages. The owner rejects one of them.

## Tests

- The receiver ran in the local runtime of Cloudflare with a simulated Telegram: a wrong code, a package that is too large, an
  empty package, 19 MB, and a Telegram that refuses or does not answer.
- The page ran in Chromium with the size of a phone: submit with a file, a failure with a second try, and a wrong code. The bot
  made a task from the same package.
- The real receiver at Cloudflare refused a wrong code, and Telegram took one test form from it.
- Not tried: "Accept" in the real Telegram, and the page on a real phone.
