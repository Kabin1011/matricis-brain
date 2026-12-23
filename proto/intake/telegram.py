"""Telegram bot for the intake prototype. Standard library only.

The bot uses long polling. The laptop opens no port and needs no public address.
It answers one person only, in a private chat. It ignores all other people without a reply.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import cards
import forms
import pipeline
from claude_cli import ClaudeError
from repo import RepoError
from store import Store

QUIET_SECONDS = 45
POLL_SECONDS = 25


class TelegramError(Exception):
    """A request failed. The text never holds the token."""

    def __init__(self, text: str, permanent: bool = False):
        super().__init__(text)
        self.permanent = permanent  # The same request fails again, so do not try it again.


class Api:
    def __init__(self, token: str, base: str = "https://api.telegram.org"):
        self._token, self._base = token, base

    def _open(self, path: str, data: bytes | None, timeout: int) -> bytes:
        request = urllib.request.Request(f"{self._base}/{path}", data, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as reply:
                return reply.read()
        except (urllib.error.URLError, OSError) as error:
            # The address holds the token. Do not put it in the message or in the traceback.
            code = getattr(error, "code", 0)
            detail = str(code or type(error).__name__)
        if code == 409:
            detail = "409. Another copy of the bot is running. Close one of them."
        elif code == 401:
            detail = "401. The token is not correct."
        raise TelegramError(f"Telegram request failed: {detail}", permanent=code in (400, 403, 404))

    def call(self, method: str, http_timeout: int = 30, **values):
        reply = json.loads(self._open(f"bot{self._token}/{method}", json.dumps(values).encode(), http_timeout))
        return reply["result"]

    def download(self, file_id: str) -> bytes:
        info = self.call("getFile", file_id=file_id)
        return self._open(f"file/bot{self._token}/{info['file_path']}", None, 60)


def pair(api: Api, code: str, timeout: int = POLL_SECONDS) -> dict:
    """Wait until a person sends the code to the bot in a private chat. Return this person.

    The code is only on the screen of the laptop. Thus another person who finds the bot cannot become the owner.
    """
    offset = 0
    while True:
        for update in api.call("getUpdates", http_timeout=timeout + 10, timeout=timeout, offset=offset,
                               allowed_updates=["message"]):
            offset = update["update_id"] + 1
            message = update.get("message", {})
            if message.get("chat", {}).get("type") == "private" and message.get("text", "").strip() == code:
                # Confirm this update, so that the bot does not read the code as work.
                api.call("getUpdates", offset=offset, timeout=0)
                return message["from"]


class Bot:
    def __init__(self, api: Api, store: Store, config: pipeline.Config, owner: int, *,
                 run=pipeline.run, revise=pipeline.revise, clock=time.time, say=print,
                 form_url: str = ""):
        self.api, self.store, self.config, self.owner = api, store, config, owner
        self._run, self._revise, self._clock, self._say = run, revise, clock, say
        self._form_url = form_url
        self._last_item = clock() if store.waiting() else None

    def _send(self, text: str, **extra) -> int:
        return self.api.call("sendMessage", chat_id=self.owner, text=text[:cards.LIMIT], **extra)["message_id"]

    def _send_card(self, number: int) -> None:
        row = self.store.draft(number)
        self.store.set_card(number, self._send(cards.card(row), parse_mode="HTML", reply_markup=cards.buttons(row)))

    def _refresh_card(self, number: int) -> None:
        row = self.store.draft(number)
        if row["card"]:
            self.api.call("editMessageText", chat_id=self.owner, message_id=row["card"], text=cards.card(row),
                          parse_mode="HTML", reply_markup=cards.buttons(row))

    # Input
    def step(self) -> None:
        """Get new updates one time, then read the inbox when the owner stopped sending."""
        wait = 5 if self._last_item else POLL_SECONDS
        updates = self.api.call("getUpdates", http_timeout=wait + 10, timeout=wait,
                                offset=int(self.store.get("offset", "0")),
                                allowed_updates=["message", "callback_query"])
        for update in updates:
            try:
                self._update(update)
            except TelegramError as error:
                if not error.permanent:
                    raise
                self._say(f"Skipped one update. {error}")
            # Telegram deletes the update after this. The message is in the store already.
            self.store.set("offset", str(update["update_id"] + 1))
        if self._last_item and self._clock() - self._last_item >= QUIET_SECONDS:
            self.read_inbox()

    def _update(self, update: dict) -> None:
        if "callback_query" in update:
            query = update["callback_query"]
            if query["from"]["id"] == self.owner:
                self._button(query)
            return
        message = update.get("message", {})
        sender = message.get("from", {}).get("id")
        if sender != self.owner or message.get("chat", {}).get("type") != "private":
            self._say(f"Ignored a message from user id {sender}.")
            return
        self._message(message, update["update_id"])

    def _message(self, message: dict, update_id: int) -> None:
        text = message.get("text") or message.get("caption") or ""
        if text in ("/start", "/help"):
            self._send(cards.HELP)
        elif text == "/xong":
            self.read_inbox()
        elif text == "/mau":
            self._send(cards.FORM_LINK.format(url=self._form_url) if self._form_url else cards.FORM_TEXT)
            for kind in forms.FIELDS:
                self._send(forms.blank(kind))
        elif text == "/cho":
            waiting = self.store.drafts("draft")
            for row in waiting:
                self._send_card(row["number"])
            if not waiting:
                self._send(cards.NO_WAITING)
        elif "reply_to_message" in message and (row := self.store.by_card(message["reply_to_message"]["message_id"])):
            self._revise_draft(row, text)
        else:
            picture = self._picture(message)
            if text or picture:
                self.store.add_item(text, picture, update_id)
                self._last_item = self._clock()

    def _picture(self, message: dict) -> bytes | None:
        if message.get("photo"):
            return self.api.download(message["photo"][-1]["file_id"])  # The last size is the largest.
        document = message.get("document", {})
        if document.get("mime_type", "").startswith("image/"):
            return self.api.download(document["file_id"])
        return None

    # Work
    def read_inbox(self) -> None:
        self._last_item = None
        count = len(self.store.waiting())
        if not count:
            return
        self._send(cards.READING.format(n=count))
        try:
            numbers, warnings = self._run(self.store, self.config)
        except (ClaudeError, RepoError) as error:
            self._send(cards.FAILED.format(error=error))
            return
        if not numbers:
            self._send(cards.NOTHING)
        for number in numbers:
            self._send_card(number)
        if warnings:
            self._send("\n".join([cards.CHECK, *[f"• {line}" for line in warnings]]))

    def _revise_draft(self, row: dict, note: str) -> None:
        if row["state"] != "draft" or not note:
            self._send(cards.CLOSED)
            return
        self._send(cards.REVISING.format(id=row["id"]))
        try:
            number = self._revise(self.store, self.config, row["number"], note)
        except (ClaudeError, RepoError, forms.FormError) as error:
            self._send(f"{row['id']}: {error}")
            return
        if number:
            self._refresh_card(row["number"])
            self._send_card(number)

    def _button(self, query: dict) -> None:
        action, _, value = query.get("data", "").partition(":")
        number, answer = int(value), ""
        if action == "ask":
            found = pipeline.questions(self.store, number)
            self._send("\n".join([cards.ASK_BOSS, "", *found]) if found else cards.NO_QUESTIONS)
        elif action == "approve":
            row = self.store.draft(number)
            refused = cards.MISSING if row and row["draft"].get("missing") else cards.CLOSED
            answer = "" if pipeline.approve(self.store, number) else refused
            self._refresh_card(number)
        elif action == "reject":
            answer = "" if self.store.decide(number, "rejected") else cards.CLOSED
            self._refresh_card(number)
        self.api.call("answerCallbackQuery", callback_query_id=query["id"], text=answer)

    def forever(self) -> None:
        delay = 5
        while True:
            try:
                self.step()
                delay = 5
            except TelegramError as error:
                self._say(f"{error} Next try in {delay} s.")
                time.sleep(delay)
                delay = min(delay * 2, 300)
