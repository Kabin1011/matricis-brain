"""Telegram bot for the intake prototype. Standard library only.

The bot uses long polling. The laptop opens no port and needs no public address.
It answers one person only, in a private chat. It ignores all other people without a reply.

The window of the Matricis app gives the same orders as the buttons in Telegram. One thread does all work, one order
after the other. A second thread only waits for Telegram, so the orders of the app also work without a connection.
"""
from __future__ import annotations

import contextlib
import json
import queue
import secrets
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import cards
import discover
import forms
import pipeline
import repeats
import rpi
from agents import Agents, NoQuota
from claude_cli import ClaudeError
from repo import RepoError
from store import Store

QUIET_SECONDS = 45
POLL_SECONDS = 25
COMPARE_AGAIN_SECONDS = 1800  # After an error, for example a usage limit.
IDLE_SECONDS = 5
LOOK_SECONDS = 30  # Time between two looks for new repositories.
KEPT_REPLIES = 20
SLOW = ("plan", "build", "push")
DRAFT_ORDERS = ("plan", "approve", "reject", "join", "split", "correct", "move")
PLAN_ORDERS = ("build", "push", "drop", "answer")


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

    def send_file(self, chat_id: int, name: str, data: bytes, kind: str = "document", caption: str = "") -> None:
        mark = secrets.token_hex(16)
        head = (f'--{mark}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
                f'--{mark}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'
                f'--{mark}\r\nContent-Disposition: form-data; name="{kind}"; filename="{name}"\r\n'
                f'Content-Type: {"image/png" if kind == "photo" else "text/plain; charset=utf-8"}\r\n\r\n')
        body = head.encode() + data + f"\r\n--{mark}--\r\n".encode()
        self._open(f"bot{self._token}/send{kind.capitalize()}", body, 60, f"multipart/form-data; boundary={mark}")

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
    def __init__(self, api: Api | None, store: Store, configs: list[pipeline.Config], owner: int, *,
                 clock=time.time, say=print, ask=None, form_url: str = "",
                 finder: discover.Finder | None = None):
        self.api, self.store, self.owner = api, store, owner
        self.configs = {config.name: config for config in configs}  # One for each repository.
        self._clock, self._say = clock, say
        self._form_url, self._ask = form_url, ask or Agents(store)
        waiting = len(store.waiting())
        # The owner can still answer the question about the repository after a restart. Do not ask again.
        self._last_item = clock() if waiting and store.get("inbox") != str(waiting) else None
        self._next_compare = 0.0
        if configs[0].name:
            store.name_repo(configs[0].name)
        self._finder, self._next_look = finder, 0.0
        store.set("repos", json.dumps(list(self.configs)))
        self._error, self._made = "", 0  # Of the last action: the error, and the number of the new draft.
        self._problem = ""  # A fault in bot.json that the owner knows.

    # Output. Without a connection, the messages stay in the store in their order until the connection is good again.
    def _post(self, kind: str, *values) -> None:
        if self.api is None:
            return
        if not self._outbox():
            try:
                getattr(self, f"_post_{kind}")(*values)
                return
            except TelegramError as error:
                if error.permanent:
                    self._say(f"Telegram refused a message. {error}")
                    return
        entry = [kind, *values]
        # A card shows the state at the time of the sending, so one entry for each card is sufficient.
        self._keep([old for old in self._outbox() if old != entry] + [entry])

    def _outbox(self) -> list:
        return json.loads(self.store.get("outbox", "[]"))

    def _keep(self, entries: list) -> None:
        self.store.set("outbox", json.dumps(entries))

    def _flush(self) -> None:
        while entries := self._outbox():
            kind, *values = entries[0]
            try:
                getattr(self, f"_post_{kind}")(*values)
            except TelegramError as error:
                if not error.permanent:
                    return
                self._say(f"Telegram refused a message. {error}")
            self._keep(entries[1:])

    def _post_text(self, text: str, extra: dict) -> int:
        return self.api.call("sendMessage", chat_id=self.owner, text=text[:cards.LIMIT], **extra)["message_id"]

    def _post_card(self, number: int) -> None:
        row = self._row(number)
        extra = {"parse_mode": "HTML", "reply_markup": cards.buttons(row)}
        self.store.set_card(number, self._post_text(cards.card(row), extra))

    def _post_refresh(self, number: int) -> None:
        row = self._row(number)
        if row["card"]:
            self.api.call("editMessageText", chat_id=self.owner, message_id=row["card"], text=cards.card(row),
                          parse_mode="HTML", reply_markup=cards.buttons(row))

    def _post_plan(self, number: int) -> None:
        row = self.store.plan(number)
        extra = {"parse_mode": "HTML", "reply_markup": cards.plan_buttons(row)}
        self.store.set_plan_card(number, self._post_text(cards.plan_card(row), extra))

    def _post_plan_file(self, number: int) -> None:
        row = self.store.plan(number)
        self.api.send_file(self.owner, f"{row['id']}-plan-{number}.txt", rpi.plan_markdown(row).encode())

    def _post_photo(self, path: str, caption: str) -> None:
        if Path(path).is_file():
            self.api.send_file(self.owner, "page.png", Path(path).read_bytes(), "photo", caption[:1000])

    def _post_plan_refresh(self, number: int) -> None:
        row = self.store.plan(number)
        if row["card"]:
            self.api.call("editMessageText", chat_id=self.owner, message_id=row["card"], text=cards.plan_card(row),
                          parse_mode="HTML", reply_markup=cards.plan_buttons(row))

    def _send(self, text: str, **extra) -> None:
        self._post("text", text, extra)

    def _row(self, number: int) -> dict:
        return dict(self.store.draft(number), repeats=self.store.repeats(number), can_move=len(self.configs) > 1)

    def _config(self, draft: int) -> pipeline.Config:
        """Return the settings of the repository of a draft."""
        name = self.store.draft(draft)["draft"].get("repo", "")
        config = self.configs.get(name) or (self._finder and self._finder.get(name))
        if config is None:
            raise RepoError(f"There is no repository with the name {name}. Its folder can be at a different place now.")
        return config

    # Repositories
    def _look(self) -> None:
        """Offer a new repository of a session, and use a change in bot.json, without a restart."""
        if self._finder is None or self._clock() < self._next_look:
            return
        self._next_look = self._clock() + LOOK_SECONDS
        try:
            new = self._finder.look()
        except Exception as error:  # The owner can be in the middle of a change of the file. Keep the old settings.
            problem = f"The new bot.json is not in use: {error}"
            if self._problem != problem:
                self._problem = problem
                self.store.set("error", problem)
                self._send(cards.BAD_SETTINGS.format(error=error))
            return
        if self._problem and self.store.get("error") == self._problem:
            self.store.set("error", "")
        self._problem = ""
        self._show_repos()
        if new:
            rows = {row["name"]: row["path"] for row in self._finder.rows()}
            self._send(cards.NEW_REPOS.format(list="\n".join(f"{name}: {rows[name]}" for name in new)))

    def _show_repos(self) -> None:
        """Give the repositories to the app."""
        self.configs = self._finder.configs()
        for name, value in (("repos", list(self.configs)), ("repo_info", self._finder.rows())):
            if self.store.get(name) != (text := json.dumps(value)):
                self.store.set(name, text)

    def _repo_order(self, action: str, name: str, commands: str = "") -> str:
        """Hide or show a repository that the bot found, or allow its commands."""
        if self._finder is None:
            return "no_repo"
        if action == "trust":
            if not self._finder.allow(name, commands):
                return "old_commands"
            self._send(cards.ALLOWED.format(repo=name))
        elif not self._finder.hide(name, action == "hide"):
            return "no_repo"
        self._show_repos()
        return ""

    def _list_repos(self) -> None:
        rows = self._finder.rows() if self._finder else []
        self._send(cards.repo_list(rows), reply_markup=cards.repo_list_buttons(rows))

    def _send_card(self, number: int) -> None:
        self._post("card", number)

    def _refresh_card(self, number: int) -> None:
        self._post("refresh", number)

    def _send_plan(self, number: int) -> None:
        self._post("plan", number)
        self._post("plan_file", number)

    def _refresh_plan(self, number: int) -> None:
        self._post("plan_refresh", number)

    def _show_joined(self, numbers: list[int]) -> None:
        """Tell the owner about the joined tasks. Show the new facts on the cards of the first tasks."""
        # A message has room for some tasks only.
        for start in range(0, len(numbers), 5):
            rows = [self.store.draft(number) for number in numbers[start:start + 5]]
            firsts = {number: self.store.draft(number) for number in {row["draft"]["same"]["number"] for row in rows}}
            text, keys = cards.joined(rows, firsts)
            self._send(text, reply_markup=keys)
            for number in [row["number"] for row in rows] + sorted(firsts):
                self._refresh_card(number)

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
            if not self._outbox():  # An old step is not news when the connection is good again.
                self._send(cards.STEP[step].format(id=name))
        return report

    # Input
    def step(self) -> None:
        """Get new updates one time, and do the work that they give."""
        self._take(self._updates(*self._next()))
        self._idle()

    def _next(self) -> tuple[int, int]:
        """Return the number of the next update, and the time to wait for it."""
        return int(self.store.get("offset", "0")), 5 if self._last_item else POLL_SECONDS

    def _updates(self, offset: int, wait: int) -> list[dict]:
        return self.api.call("getUpdates", http_timeout=wait + 10, timeout=wait, offset=offset,
                             allowed_updates=["message", "callback_query"])

    def _take(self, updates: list[dict]) -> None:
        self._flush()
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

    def _idle(self) -> None:
        """Read the inbox when the owner stopped sending. Compare the tasks that are new."""
        self._look()
        if self._last_item and self._clock() - self._last_item >= QUIET_SECONDS:
            self._last_item = None
            self._read_or_ask()
        self._tell_quota()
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
            self._last_item = None
            self._read_or_ask()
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
        elif text == "/repo":
            self._list_repos()
        elif text == "/trung":
            self._find_repeats(asked=True)
        elif "reply_to_message" in message and (row := self.store.by_card(message["reply_to_message"]["message_id"])):
            self._note("correct", row["number"], text)
        elif "reply_to_message" in message and (
                row := self.store.plan_by_card(message["reply_to_message"]["message_id"])):
            self._note("answer", row["number"], text)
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
    def _read_or_ask(self) -> None:
        """Read the inbox. With more than one repository, ask the owner for the repository first."""
        count = len(self.store.waiting())
        if len(self.configs) == 1:
            self._read(next(iter(self.configs)))
        elif count:
            self.store.set("inbox", str(count))
            self._send(cards.ASK_REPO.format(n=count), reply_markup=cards.repo_buttons("inbox", list(self.configs)))

    def _read(self, repo: str, only: int = 0) -> str:
        """Read the messages of the inbox as tasks for one repository."""
        self._error, self._made = "", 0
        if repo not in self.configs:
            return "no_repo"
        count = 1 if only else len(self.store.waiting())
        if not only:
            self._last_item = None
            self.store.set("inbox", "")
        if not count:
            return ""
        self._unhold("read")
        self._send(cards.READING.format(n=count))
        try:
            with self._working("", "read"), self._ask.work(f"read:{repo}"):
                numbers, warnings = pipeline.run(self.store, self.configs[repo], self._ask, only)
        except NoQuota as error:
            self._hold("read", 0, error, repo=repo, only=only)
            return "held"
        except (ClaudeError, RepoError) as error:
            self._error = str(error)
            self._send(cards.FAILED.format(error=error))
            if len(self.configs) > 1:
                self._read_or_ask()  # The messages are still in the inbox. The owner tries again with a button.
            return "error"
        if not numbers:
            self._send(cards.NOTHING)
        joined = [number for number in numbers if self.store.draft(number)["state"] == "duplicate"]
        for number in numbers:
            if number not in joined:
                self._send_card(number)
                self._made = self._made or number
        self._show_joined(joined)
        if warnings:
            self._send("\n".join([cards.CHECK, *[f"• {line}" for line in warnings]]))
        return "" if numbers else "nothing"

    def _find_repeats(self, asked: bool) -> None:
        """Compare all open tasks. When the owner did not ask, send a message only for a result."""
        if asked:
            self._send(cards.COMPARING)
        try:
            with self._working("", "compare"):
                found = repeats.compare_open(self.store, self._ask)
        except ClaudeError as error:
            self._next_compare = max(self._clock() + COMPARE_AGAIN_SECONDS, getattr(error, "until", 0))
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

    # Actions of the owner. Each one returns "" or the reason why it did nothing, a key of `cards.REFUSED`.
    def _act(self, action: str, number: int, *note: str) -> str:
        self._error, self._made = "", 0
        self._unhold(action, number)
        try:
            with self._ask.work(f"{action}:{number}"):
                return getattr(self, f"_{action}")(number, *note)
        except NoQuota as error:
            self._hold(action, number, error, note="".join(note))
            return "held"
        except (ClaudeError, RepoError, forms.FormError) as error:
            self._error = str(error)
            return "error"

    # Work that waits for quota. The owner starts it again, and it continues after the last finished step.
    def _held(self) -> list[dict]:
        return json.loads(self.store.get("held", "[]"))

    def _hold(self, action: str, number: int, error: NoQuota, **more) -> None:
        name = self._name(action, number)
        entry = {"id": f"{action}:{number}", "task": name, "until": error.until, "step": error.step, "told": False, **more}
        self.store.set("held", json.dumps([*self._held(), entry]))
        self._send(cards.HELD.format(name=name or cards.INBOX, step=cards.STEP_NAMES.get(error.step, error.step),
                                     time=self._when(error.until)))

    def _unhold(self, action: str, number: int = 0) -> None:
        self.store.set("held", json.dumps([entry for entry in self._held() if entry["id"] != f"{action}:{number}"]))

    def _when(self, moment: float) -> str:
        there, now = time.localtime(moment), time.localtime(self._clock())
        return time.strftime("%H:%M" if there[:3] == now[:3] else "%H:%M %d/%m", there)

    def _tell_quota(self) -> None:
        """Tell the owner one time that work can go on. Do not start it."""
        entries = self._held()
        ready = [entry for entry in entries if not entry["told"] and entry["until"] <= self._clock()]
        for entry in ready:
            entry["told"] = True
            self._send(cards.QUOTA_BACK.format(name=entry["task"] or cards.INBOX),
                       reply_markup=cards.go_button(entry["id"]))
        if ready:
            self.store.set("held", json.dumps(entries))

    def _go(self, key: str) -> str:
        """Start work again that waits for quota."""
        entry = next((entry for entry in self._held() if entry["id"] == key), None)
        if entry is None:
            self._send(cards.CLOSED)
            return "closed"
        action, _, number = key.partition(":")
        if action == "read":
            return self._read(entry["repo"], entry["only"])
        if entry["note"]:
            return self._note(action, int(number), entry["note"])
        return self._start(action, int(number))

    def _name(self, action: str, number: int) -> str:
        row = self.store.plan(number) if action in PLAN_ORDERS else self.store.draft(number)
        return row["id"] if row else ""

    def _note(self, action: str, number: int, note: str) -> str:
        """Change a draft or a plan. Send the result to the phone, because the owner wrote a text."""
        refused = self._act(action, number, note)
        if refused == "error":
            self._send(f"{self._name(action, number)}: {self._error}")
        elif refused and refused != "held":
            self._send(cards.REFUSED[refused])
        return refused

    def _start(self, action: str, number: int) -> str:
        """Do an action that can be slow. Send a failure to the phone, because the owner can be away then."""
        refused = self._act(action, number)
        if refused == "error":
            self._send(cards.FAILED_STEP.format(id=self._name(action, number), error=self._error))
        elif refused and refused not in ("held", "commands", "no_commands"):  # A card has the text already.
            self._send(cards.REFUSED[refused])
        return refused

    def _button(self, query: dict) -> None:
        action, _, value = query.get("data", "").partition(":")
        if action in ("hide", "show", "trust"):
            commands = ""
            if action == "trust":
                # The button has a mark of the commands on the card. The present commands must be the same.
                mark, _, value = value.partition(":")
                commands = next((row["commands"] for row in (self._finder.rows() if self._finder else [])
                                 if row["name"] == value and cards.mark(row["commands"]) == mark), "")
            refused = self._repo_order(action, value, commands)
            self.api.call("answerCallbackQuery", callback_query_id=query["id"], text=cards.REFUSED.get(refused, ""))
            if action != "trust" and not refused:
                self._list_repos()
            return
        if action in ("inbox", "move", "go"):
            self.api.call("answerCallbackQuery", callback_query_id=query["id"])
            if action == "inbox":
                self._read(value)
            elif action == "go":
                self._go(value)
            else:
                number, _, name = value.partition(":")
                self._note("move", int(number), name)
            return
        number, answer = int(value), ""
        if action in SLOW:
            # Answer first. Telegram shows an error on the phone when the answer comes late.
            self.api.call("answerCallbackQuery", callback_query_id=query["id"])
            self._start(action, number)
            return
        if action == "repo":
            text = cards.MOVE_REPO.format(id=self._name(action, number))
            self._send(text, reply_markup=cards.repo_buttons(f"move:{number}", list(self.configs)))
        elif action == "ask":
            found = pipeline.questions(self.store, number)
            self._send("\n".join([cards.ASK_BOSS, "", *found]) if found else cards.NO_QUESTIONS)
        else:
            refused = self._act(action, number)
            answer = cards.REFUSED.get(refused, cards.SPLIT if action == "split" else "")
        self.api.call("answerCallbackQuery", callback_query_id=query["id"], text=answer)

    def order(self, line: str) -> None:
        """Do one order of the app, and keep the result for the app. The order is one line of JSON."""
        try:
            order = json.loads(line)
            key, action, number = str(order["id"]), order["do"], int(order.get("number", 0))
            note, name, repo = str(order.get("note", "")).strip(), order.get("task", ""), str(order.get("repo", ""))
        except (ValueError, TypeError, KeyError):
            self._say("Ignored an order of the app that has an error.")
            return
        if action == "add":
            refused = self._add(note, repo)
        elif action == "read":
            refused = self._read(repo)
        elif action == "go":
            # A build needs the question of the app process, so the app gives it as a new order.
            refused = "closed" if note.startswith(("build:", "push:")) else self._go(note)
        elif action in ("hide", "show", "trust"):
            refused = self._repo_order(action, repo, note)
        elif action not in DRAFT_ORDERS + PLAN_ORDERS or self._name(action, number) != name:
            refused = "closed"  # The owner approved a different task than the number says.
        elif action in ("correct", "answer", "move"):
            refused = self._note(action, number, repo if action == "move" else note)
        else:
            refused = self._start(action, number) if action in SLOW else self._act(action, number)
        reply = {"id": key, "result": refused or "done", "detail": self._error if refused == "error" else "",
                 "number": self._made}
        replies = json.loads(self.store.get("replies", "[]"))
        self.store.set("replies", json.dumps((replies + [reply])[-KEPT_REPLIES:]))

    def _add(self, text: str, repo: str) -> str:
        """Read a request that the owner wrote in the app. Messages from the phone stay in the inbox."""
        self._error, self._made = "", 0
        if not text:
            return "nothing"
        if repo not in self.configs:
            return "no_repo"
        self.store.add_item(text, None)
        return self._read(repo, self.store.newest_item())

    def _move(self, number: int, repo: str) -> str:
        """Give a draft to a different repository."""
        row = self.store.draft(number)
        if repo not in self.configs:
            return "no_repo"
        if row["state"] != "draft" or row["draft"].get("repo") == repo:
            return "closed"
        self._send(cards.MOVING.format(id=row["id"], repo=repo))
        with self._working(row["id"], "revise"):
            new = pipeline.move(self.store, self.configs[repo], number, self._ask)
        if not new:
            return "closed"
        self._made = new
        self._refresh_card(number)
        self._send_card(new)
        return ""

    def _approve(self, number: int) -> str:
        row = self.store.draft(number)
        refused = "missing" if row and row["draft"].get("missing") else "closed"
        done = pipeline.approve(self.store, number)
        self._refresh_card(number)
        return "" if done else refused

    def _reject(self, number: int) -> str:
        done = self.store.decide(number, "rejected")
        self._refresh_card(number)
        return "" if done else "closed"

    def _join(self, number: int) -> str:
        if not self.store.join(number):
            return "join_closed"
        self._made = self.store.draft(number)["draft"]["same"]["number"]
        self._show_joined([number])
        return ""

    def _split(self, number: int) -> str:
        first = self.store.split(number)
        if not first:
            return "closed"
        self._refresh_card(first)
        self._send_card(number)
        return ""

    def _drop(self, number: int) -> str:
        dropped = any(self.store.move_plan(number, state, "rejected") for state in ("waiting", "built"))
        self._refresh_plan(number)
        return "" if dropped else "closed"

    def _correct(self, number: int, note: str) -> str:
        row = self.store.draft(number)
        if row["state"] != "draft" or not note:
            return "closed"
        self._send(cards.REVISING.format(id=row["id"]))
        with self._working(row["id"], "revise"):
            new = pipeline.revise(self.store, self._config(number), number, note, self._ask)
        if not new:
            return "closed"
        self._made = new
        self._refresh_card(number)
        self._send_card(new)
        return ""

    def _answer(self, number: int, note: str) -> str:
        row = self.store.plan(number)
        if row["state"] != "waiting" or not note:
            return "closed"
        with self._working(row["id"], "plan"):
            self._progress(row["id"])("plan")
            new = rpi.revise_plan(self.store, self._config(row["draft"]), number, note, self._ask, self._progress(row["id"]))
        if not new:
            return "closed"
        self._refresh_plan(number)
        self._send_plan(new)
        return ""

    def _plan(self, number: int) -> str:
        """Research and plan. This changes no code."""
        row = self.store.draft(number)
        if row is None:
            return "closed"
        with self._working(row["id"], "research"):
            plan = rpi.make_plan(self.store, self._config(number), number, self._ask, self._progress(row["id"]))
        if plan is None:
            return "missing" if row["draft"].get("missing") else "closed"
        self._refresh_card(number)
        self._send_plan(plan)
        return ""

    def _build(self, number: int) -> str:
        """Change code. Only the owner starts this, with the button under a plan or in the app."""
        row = self.store.plan(number)
        if row is None:
            return "closed"
        config = self._config(row["draft"])
        commands = self._finder.question(config.name) if self._finder else None
        if commands is not None:
            self._show_repos()
            self._send(cards.allow(config.name, commands), reply_markup=cards.allow_button(config.name, commands))
            return "commands" if commands else "no_commands"
        with self._working(row["id"], "build"):
            result = rpi.build(self.store, config, number, self._ask, self._progress(row["id"]))
        if result is None:
            return "answer_first" if rpi.blocked(row) and row["state"] == "waiting" else "closed"
        self._send(cards.result_card(self.store.plan(number)), parse_mode="HTML")
        for path, caption in cards.pictures(self.store.plan(number)):
            self._post("photo", path, caption)
        self._refresh_plan(number)
        return ""

    def _push(self, number: int) -> str:
        row = self.store.plan(number)
        if row is None or not rpi.push(self.store, number):
            return "closed"
        self._send(cards.PUSHED.format(id=row["id"], branch=row["branch"]))
        self._refresh_plan(number)
        return ""

    def recover(self) -> None:
        """Tell the owner about a build that stopped with the program. Do not start it again."""
        for number in self.store.stopped_builds():
            self._send(cards.STOPPED.format(id=self.store.plan(number)["id"]))

    def _listen(self, asks: queue.Queue, events: queue.Queue) -> None:
        """Wait for Telegram in a thread. Do no work here, and do not use the store."""
        while True:
            offset, wait, delay = asks.get()
            time.sleep(delay)
            try:
                events.put(("updates", self._updates(offset, wait)))
            except Exception as error:
                events.put(("error", error))

    def forever(self, events: queue.Queue | None = None, until=lambda: False) -> None:
        """Do the work of Telegram and of the app until `until` is true. The app puts ("order", line) in `events`."""
        events, asks, delay = events or queue.Queue(), queue.Queue(), 5
        self.store.set("work", "")
        self.recover()
        if self.api is not None:
            threading.Thread(target=self._listen, args=(asks, events), daemon=True).start()
            asks.put((*self._next(), 0))
        while not until():
            try:
                kind, value = events.get(timeout=IDLE_SECONDS)
            except queue.Empty:
                kind, value = "", None
            if kind == "order":
                self.order(value)
            elif kind == "updates":
                try:
                    self._take(value)
                except TelegramError as error:
                    kind, value = "error", error
                else:
                    delay = 5
                    if self.store.get("error") != self._problem:
                        self.store.set("error", self._problem)
                    asks.put((*self._next(), 0))
            if kind == "error":
                if not isinstance(value, TelegramError):
                    raise value
                self.store.set("error", str(value))
                self._say(f"{value} Next try in {delay} s.")
                asks.put((*self._next(), delay))
                delay = min(delay * 2, 300)
            self._idle()
