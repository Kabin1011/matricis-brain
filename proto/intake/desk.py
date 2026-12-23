"""The front desk of the bot. It answers the phone at once, also while a long step runs. Standard library only.

A plan or a build can take many minutes, and the bot does one job at a time. The desk runs in the thread that waits
for Telegram. It keeps each update in the store, and it does only what needs no model and no repository:
  - it asks what new messages are for,
  - it says that a pressed button waits for the present job,
  - it shows what the bot does now and what waits for the owner.
"""
from __future__ import annotations

import json
import time

import cards
from store import Store
from telegram_api import TelegramError

STATUS = ("/viec", "/cho")
TEXT_FILES = (".txt", ".md", ".log", ".csv", ".json")
LONGEST_FILE = 200_000  # Bytes of a text file that the bot reads.
MOST_ANSWERS = 3  # Tasks that the question about new messages offers.


def content(message: dict) -> str:
    """Return what the bot can read in a message: "command", "reply", "text", "picture", "file" or ""."""
    document = message.get("document", {})
    if (message.get("text") or "").startswith("/"):
        return "command"
    if message.get("photo") or document.get("mime_type", "").startswith("image/"):
        return "picture"
    if document.get("file_name", "").lower().endswith(TEXT_FILES) and document.get("file_size", 0) <= LONGEST_FILE:
        return "file"
    return "text" if message.get("text") or message.get("caption") else ""


class Desk:
    """`api` can be None: the app works without Telegram. Each thread needs a `Desk` with a store of its own."""

    def __init__(self, api, store: Store, owner: int, clock=time.time):
        self.api, self.store, self.owner, self._clock = api, store, owner, clock

    def mine(self, update: dict) -> bool:
        """True for a button and for a private message of the owner."""
        if "callback_query" in update:
            return update["callback_query"]["from"]["id"] == self.owner
        message = update.get("message", {})
        return message.get("from", {}).get("id") == self.owner and message.get("chat", {}).get("type") == "private"

    def take(self, updates: list[dict]) -> None:
        """Keep new updates for the bot, and answer the ones that need no work."""
        work = json.loads(self.store.get("work") or "{}")
        kept, asks = [], False
        for update in updates:
            query, message = update.get("callback_query"), update.get("message", {})
            if not self.mine(update):
                kept.append(update)  # The bot writes these to its log.
            elif query:
                action, _, value = query.get("data", "").partition(":")
                if action == "card":
                    self._quietly("answerCallbackQuery", callback_query_id=query["id"])
                    self._show(value)
                    continue
                if work:
                    self._quietly("answerCallbackQuery", callback_query_id=query["id"], text=cards.later(work))
                    query["answered"] = True
                kept.append(update)
            elif message.get("text") in STATUS:
                self.status()
            else:
                kept.append(update)
                asks = asks or (content(message) not in ("", "command") and not self._answers_a_card(message))
        self.store.keep_news(kept, updates[-1]["update_id"] + 1 if updates else 0)
        if asks and self.many():
            self.offer()

    def _answers_a_card(self, message: dict) -> bool:
        card = message.get("reply_to_message", {}).get("message_id")
        return bool(card) and any(find(card) for find in (self.store.by_card, self.store.plan_by_card, self.store.errand_by_card))

    def _quietly(self, method: str, **values):
        """Do a request that is not important. Return None when it fails."""
        try:
            return self.api.call(method, **values)
        except TelegramError:
            return None

    def _send(self, text: str, **extra):
        return self._quietly("sendMessage", chat_id=self.owner, text=text[:cards.LIMIT], **extra)

    # New messages
    def many(self) -> bool:
        """True when the owner must say what new messages are for."""
        return len(json.loads(self.store.get("repos", "[]"))) > 1

    def _count(self) -> int:
        """Return the number of messages in the inbox, with the ones that the bot did not take yet."""
        new = [update["message"] for update in self.store.news() if "message" in update and self.mine(update)]
        return self.store.waiting_count() + sum(
            content(message) not in ("", "command") and not self._answers_a_card(message) for message in new)

    def offer(self) -> None:
        """Ask what the messages in the inbox are for. There is one question only, below the newest message."""
        if self.api is None or not (count := self._count()):
            return
        keys = cards.picker(json.loads(self.store.get("repos", "[]")), self.open_questions())
        sent = self._send(cards.PICK.format(n=count), reply_markup=keys)
        if sent:
            self.close_offer()
            self.store.set("picker", str(sent["message_id"]))

    def close_offer(self) -> None:
        """Remove the question from the phone."""
        old = self.store.get("picker")
        if old.isdigit() and self.api is not None:
            self._quietly("deleteMessage", chat_id=self.owner, message_id=int(old))
        self.store.set("picker", "")

    def open_questions(self) -> list[tuple[str, str]]:
        """Return the open tasks that wait for an answer, newest first: the data of the button, and its text."""
        found = []
        for row in reversed(self.store.open_drafts()):
            plan = self.store.newest_plan(row["number"]) if row["state"] == "approved" else None
            if plan and plan["state"] == "waiting" and plan["plan"]["questions"]:
                found.append((f"toplan:{plan['number']}", f"{row['id']}: {row['draft']['title']}"))
            elif row["state"] == "draft" and row["draft"]["questions"]:
                found.append((f"todraft:{row['number']}", f"{row['id']}: {row['draft']['title']}"))
        return found[:MOST_ANSWERS]

    # State
    def status(self) -> None:
        """Say what the bot does now and what waits for the owner. This reads the store only."""
        work = json.loads(self.store.get("work") or "{}")
        held = json.loads(self.store.get("held", "[]"))
        text, keys = cards.status(work, self._clock(), self._waiting(), held, self._count() if self.many() else 0)
        self._send(text, reply_markup=keys)

    def _waiting(self) -> list[dict]:
        """Return the things that wait for the owner, newest first: the button, the id, the title and the next action."""
        found = [{"key": f"card:n{row['number']}", "id": row["id"], "title": row["title"], "next": "approve_errand"}
                 for row in self.store.errands("waiting")]
        for row in self.store.open_drafts():
            plan = self.store.newest_plan(row["number"]) if row["state"] == "approved" else None
            if plan and plan["state"] == "running":
                continue
            source = plan or row
            key = f"card:p{plan['number']}" if plan else f"card:d{row['number']}"
            questions = (plan["plan"] if plan else row["draft"])["questions"]
            if plan and plan["state"] == "built":
                todo = "push"
            elif any(item["blocking"] for item in questions):
                todo = "answer"
            else:
                todo = "approve_plan" if plan else "approve_task"
            found.append({"key": key, "id": source["id"], "title": row["draft"]["title"], "next": todo})
        return found

    def _show(self, value: str) -> None:
        """Send a card again, below the newest message."""
        kind, number = value[:1], int(value[1:]) if value[1:].isdigit() else 0
        if kind == "d" and self.store.draft(number):
            self.post_card(number, self._quietly)
        elif kind == "p" and self.store.plan(number):
            self.post_plan(number, self._quietly)
        elif kind == "n" and self.store.errand(number):
            self.post_errand(number, self._quietly)

    # Cards. `call` does the request, so the bot can keep a card that it cannot send now.
    def row(self, number: int) -> dict:
        return dict(self.store.draft(number), repeats=self.store.repeats(number), can_move=self.many())

    def _post(self, call, text: str, keys: dict, keep) -> None:
        sent = call("sendMessage", chat_id=self.owner, text=text, parse_mode="HTML", reply_markup=keys)
        if sent:
            keep(sent["message_id"])

    def post_card(self, number: int, call) -> None:
        row = self.row(number)
        self._post(call, cards.card(row), cards.buttons(row), lambda card: self.store.set_card(number, card))

    def post_plan(self, number: int, call) -> None:
        row = self.store.plan(number)
        self._post(call, cards.plan_card(row), cards.plan_buttons(row), lambda card: self.store.set_plan_card(number, card))

    def post_errand(self, number: int, call) -> None:
        row = self.store.errand(number)
        self._post(call, cards.errand_card(row), cards.errand_buttons(row),
                   lambda card: self.store.set_errand_card(number, card))
