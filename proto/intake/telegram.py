"""Telegram bot for the intake prototype. Standard library only.

The bot uses long polling. The laptop opens no port and needs no public address.
It answers one person only, in a private chat. It ignores all other people without a reply.
"""
from __future__ import annotations

import contextlib
import json
import secrets
import time
import urllib.error
import urllib.request

import cards
import forms
import pipeline
import repeats
import rpi
from claude_cli import ClaudeError
from claude_cli import ask as claude_ask
from repo import RepoError
from store import Store

QUIET_SECONDS = 45
POLL_SECONDS = 25
COMPARE_AGAIN_SECONDS = 1800  # After an error, for example a usage limit.


class TelegramError(Exception):
    """A request failed. The text never holds the token."""

    def __init__(self, text: str, permanent: bool = False):
        super().__init__(text)
        self.permanent = permanent  # The same request fails again, so do not try it again.


class Api:
    def __init__(self, token: str, base: str = "https://api.telegram.org"):
        self._token, self._base = token, base

    def _open(self, path: str, data: bytes | None, timeout: int, kind: str = "application/json") -> bytes:
        request = urllib.request.Request(f"{self._base}/{path}", data, {"Content-Type": kind})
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

    def send_file(self, chat_id: int, name: str, text: str) -> None:
        mark = secrets.token_hex(16)
        body = (f'--{mark}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
                f'--{mark}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
                f'Content-Type: text/plain; charset=utf-8\r\n\r\n{text}\r\n--{mark}--\r\n')
        self._open(f"bot{self._token}/sendDocument", body.encode(), 60, f"multipart/form-data; boundary={mark}")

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
                 run=pipeline.run, revise=pipeline.revise, clock=time.time, say=print, ask=claude_ask,
                 form_url: str = ""):
        self.api, self.store, self.config, self.owner = api, store, config, owner
        self._run, self._revise, self._clock, self._say = run, revise, clock, say
        self._form_url, self._ask = form_url, ask
        self._last_item = clock() if store.waiting() else None
        self._next_compare = 0.0

    def _send(self, text: str, **extra) -> int:
        return self.api.call("sendMessage", chat_id=self.owner, text=text[:cards.LIMIT], **extra)["message_id"]

    def _row(self, number: int) -> dict:
        return dict(self.store.draft(number), repeats=self.store.repeats(number))

    def _send_card(self, number: int) -> None:
        row = self._row(number)
        self.store.set_card(number, self._send(cards.card(row), parse_mode="HTML", reply_markup=cards.buttons(row)))

    def _refresh_card(self, number: int) -> None:
        row = self._row(number)
        if row["card"]:
            self.api.call("editMessageText", chat_id=self.owner, message_id=row["card"], text=cards.card(row),
                          parse_mode="HTML", reply_markup=cards.buttons(row))

    def _show_joined(self, numbers: list[int]) -> None:
        """Tell the owner about the joined tasks. Show the new facts on the cards of the first tasks."""
        # A message has room for some tasks only.
        for start in range(0, len(numbers), 5):
            rows = [self.store.draft(number) for number in numbers[start:start + 5]]
            firsts = {number: self.store.draft(number) for number in {row["draft"]["same"]["number"] for row in rows}}
            text, keys = cards.joined(rows, firsts)
            self._send(text, reply_markup=keys)
            for number in [row["number"] for row in rows] + sorted(firsts):
                self._try_refresh(number)

    def _try_refresh(self, number: int) -> None:
        """Change an old card. The message about the change is on the phone already, so a refusal is not a problem."""
        try:
            self._refresh_card(number)
        except TelegramError as error:
            if not error.permanent:
                raise

    def _send_plan(self, number: int) -> None:
        row = self.store.plan(number)
        card = self._send(cards.plan_card(row), parse_mode="HTML", reply_markup=cards.plan_buttons(row))
        self.store.set_plan_card(number, card)
        self.api.send_file(self.owner, f"{row['id']}-plan-{number}.txt", rpi.plan_markdown(row))

    def _refresh_plan(self, number: int) -> None:
        row = self.store.plan(number)
        if row["card"]:
            self.api.call("editMessageText", chat_id=self.owner, message_id=row["card"], text=cards.plan_card(row),
                          parse_mode="HTML", reply_markup=cards.plan_buttons(row))

    # State for the app. The app reads it from the store, and shows what the bot does now.
    @contextlib.contextmanager
    def _working(self, name: str, step: str):
        self._work = {"id": name, "since": self._clock()}
        self._show_step(step)
        try:
            yield
        finally:
            self.store.set("work", "")

    def _show_step(self, step: str) -> None:
        self.store.set("work", json.dumps(dict(self._work, step=step)))

    def _progress(self, name: str):
        def report(step: str) -> None:
            self._show_step(step)
            self._send(cards.STEP[step].format(id=name))
        return report

    # Input
    def step(self) -> None:
        """Get new updates one time, then read the inbox when the owner stopped sending."""
        wait = 5 if self._last_item else POLL_SECONDS
        updates = self.api.call("getUpdates", http_timeout=wait + 10, timeout=wait,
                                offset=int(self.store.get("offset", "0")),
                                allowed_updates=["message", "callback_query"])
        for update in updates:
            if "callback_query" in update:
                # A button can start long work. Do not start it a second time after a crash.
                self.store.set("offset", str(update["update_id"] + 1))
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
        if not self._last_item and self._clock() >= self._next_compare and self.store.not_compared():
            self._find_repeats(asked=False)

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
        elif text == "/trung":
            self._find_repeats(asked=True)
        elif "reply_to_message" in message and (row := self.store.by_card(message["reply_to_message"]["message_id"])):
            self._revise_draft(row, text)
        elif "reply_to_message" in message and (
                row := self.store.plan_by_card(message["reply_to_message"]["message_id"])):
            self._revise_plan(row, text)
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
            with self._working("", "read"):
                numbers, warnings = self._run(self.store, self.config)
        except (ClaudeError, RepoError) as error:
            self._send(cards.FAILED.format(error=error))
            return
        if not numbers:
            self._send(cards.NOTHING)
        joined = [number for number in numbers if self.store.draft(number)["state"] == "duplicate"]
        for number in numbers:
            if number not in joined:
                self._send_card(number)
        self._show_joined(joined)
        if warnings:
            self._send("\n".join([cards.CHECK, *[f"• {line}" for line in warnings]]))

    def _find_repeats(self, asked: bool) -> None:
        """Compare all open tasks. When the owner did not ask, send a message only for a result."""
        if asked:
            self._send(cards.COMPARING)
        try:
            with self._working("", "compare"):
                found = repeats.compare_open(self.store, self.config.model, self._ask)
        except ClaudeError as error:
            self._next_compare = self._clock() + COMPARE_AGAIN_SECONDS
            if asked:
                self._send(f"/trung: {error}")
            else:
                self._say(f"The compare of the open tasks failed. {error}")
            return
        self._show_joined(found.joined)
        for number in found.possible + (found.known if asked else []):
            self._send_card(number)
        for item in found.started:
            self._send(cards.BOTH_STARTED.format(**item))
        if asked and not (found.joined or found.possible or found.known or found.started):
            self._send(cards.NO_REPEATS)

    def _revise_draft(self, row: dict, note: str) -> None:
        if row["state"] != "draft" or not note:
            self._send(cards.CLOSED)
            return
        self._send(cards.REVISING.format(id=row["id"]))
        try:
            with self._working(row["id"], "revise"):
                number = self._revise(self.store, self.config, row["number"], note)
        except (ClaudeError, RepoError, forms.FormError) as error:
            self._send(f"{row['id']}: {error}")
            return
        if number:
            self._refresh_card(row["number"])
            self._send_card(number)

    def _revise_plan(self, row: dict, note: str) -> None:
        if row["state"] != "waiting" or not note:
            self._send(cards.CLOSED)
            return
        try:
            with self._working(row["id"], "plan"):
                self._progress(row["id"])("plan")
                number = rpi.revise_plan(self.store, self.config, row["number"], note, self._ask,
                                         self._progress(row["id"]))
        except (ClaudeError, RepoError) as error:
            self._send(f"{row['id']}: {error}")
            return
        if number:
            self._refresh_plan(row["number"])
            self._send_plan(number)

    def _button(self, query: dict) -> None:
        action, _, value = query.get("data", "").partition(":")
        number, answer = int(value), ""
        if action in ("plan", "build", "push"):
            # Answer first. Telegram shows an error on the phone when the answer comes late.
            self.api.call("answerCallbackQuery", callback_query_id=query["id"])
            getattr(self, f"_{action}")(number)
            return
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
        elif action == "join":
            if self.store.join(number):
                self._show_joined([number])
            else:
                answer = cards.JOIN_CLOSED
        elif action == "split":
            first = self.store.split(number)
            answer = cards.SPLIT if first else cards.CLOSED
            if first:
                self._try_refresh(first)
                self._send_card(number)
        elif action == "drop":
            dropped = any(self.store.move_plan(number, state, "rejected") for state in ("waiting", "built"))
            answer = "" if dropped else cards.CLOSED
            self._refresh_plan(number)
        self.api.call("answerCallbackQuery", callback_query_id=query["id"], text=answer)

    def _plan(self, number: int) -> None:
        """Research and plan. This changes no code."""
        row = self.store.draft(number)
        if row is None:
            return
        try:
            with self._working(row["id"], "research"):
                plan = rpi.make_plan(self.store, self.config, number, self._ask, self._progress(row["id"]))
        except (ClaudeError, RepoError) as error:
            self._send(cards.FAILED_STEP.format(id=row["id"], error=error))
            return
        if plan is None:
            self._send(cards.MISSING if row["draft"].get("missing") else cards.CLOSED)
            return
        self._refresh_card(number)
        self._send_plan(plan)

    def _build(self, number: int) -> None:
        """Change code. Only the button under a plan of the owner starts this."""
        row = self.store.plan(number)
        if row is None:
            return
        try:
            with self._working(row["id"], "build"):
                result = rpi.build(self.store, self.config, number, self._ask, self._progress(row["id"]))
        except (ClaudeError, RepoError) as error:
            self._send(cards.FAILED_STEP.format(id=row["id"], error=error))
            return
        if result is None:
            self._send(cards.ANSWER_FIRST if rpi.blocked(row) and row["state"] == "waiting" else cards.CLOSED)
            return
        self._send(cards.result_card(self.store.plan(number)), parse_mode="HTML")
        self._refresh_plan(number)

    def _push(self, number: int) -> None:
        row = self.store.plan(number)
        if row is None:
            return
        try:
            done = rpi.push(self.store, number)
        except RepoError as error:
            self._send(cards.FAILED_STEP.format(id=row["id"], error=error))
            return
        self._send(cards.PUSHED.format(id=row["id"], branch=row["branch"]) if done else cards.CLOSED)
        self._refresh_plan(number)

    def recover(self) -> None:
        """Tell the owner about a build that stopped with the program. Do not start it again."""
        for number in self.store.stopped_builds():
            self._send(cards.STOPPED.format(id=self.store.plan(number)["id"]))

    def forever(self) -> None:
        delay, recovered = 5, False
        self.store.set("work", "")
        while True:
            try:
                if not recovered:
                    self.recover()
                    recovered = True
                self.step()
                delay = 5
                if self.store.get("error"):
                    self.store.set("error", "")
            except TelegramError as error:
                self.store.set("error", str(error))
                self._say(f"{error} Next try in {delay} s.")
                time.sleep(delay)
                delay = min(delay * 2, 300)
