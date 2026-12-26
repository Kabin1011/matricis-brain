# I6. Requests from a second person

Status: 2026-12-26. Decision D-055.

## Problem

The boss of the owner sends work in a chat. The owner copies the chat to the bot, copies the questions back to the boss, and
copies the answers to the bot again. The owner wants the boss to write to the bot directly. The boss must not have an effect
on a task.

## Result

| Person | Bot |
|---|---|
| Owner selects **Requesters** below `/help`, then **Invite for** a repository | Gives a link that works one time and for 24 hours. The owner sends it to the requester. |
| Requester opens the link and selects Start | Adds the person and tells the owner. That message has the button **Remove**. |
| Requester sends text, a picture, a text file or a filled form | Waits until no message comes for 60 seconds. Then it makes drafts for the owner, with the name of the requester. |
| (No action) | Sends the open questions of these drafts to the requester, one at a time, with the ready answers as buttons. |
| Requester answers with a button or a reply | Tells the owner. The answer waits in the list of answers, with the name of the requester. The task does not change. |
| Owner selects **Send answers** | Changes the task, as before. |

## Limits of a requester

The limits are in the program, and not in a prompt.

- `requester.py` does not get the bot. It writes messages to an inbox of their own, answers that wait for the owner, and its
  own setting. It has no way to open, change, approve, push or close a task.
- A button or a text of a requester never goes to the code for the owner. The program compares the account of the sender
  first. A test sends each action of the bot from the account of a requester.
- A requester sees the own words and the open questions about them. The reading of a chat does not read the code, so these
  questions have no facts from the code. Questions of a Claude Code session go to the owner only.
- A request that repeats a different task does not join it by itself. The owner gets the button "Join to".
- An answer of the owner stays when the requester answers later. "Send answers" sends only the answers that the owner saw.

## Structure

- `requester.py` has all functions and all texts of this part.
- The bot uses it in three places: an update that is not from the owner, the button "Requesters", and the idle time.
- "Send answers" has a mark of the answers that the owner saw. If a requester answers later, the bot shows the list again.
- An item of the inbox has the column `requester`. A draft has the field `requester`. Old data needs no work of the owner.

## Limits

- Each group of messages costs one reading, the same as a reading for the owner (0.03 USD at API prices, see I5). It uses the
  quota of the owner. There is no daily limit. The owner can remove a person.
- The requester does not hear when a task is done. The owner tells the person.
- One person belongs to one repository. The owner can move a draft with "Change repository".
- Not tried: two real Telegram accounts, and a real model with these messages. The tests use a local copy of the Bot API.
