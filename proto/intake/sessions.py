"""Decide in Telegram and in the app what a session of Claude Code waits for (D-048, D-051). Standard library only.

A session waits for an answer, for the approval of a plan, for a permission (for example `git push`), or for the next message
after its report. The daemon has the list. This module shows it in Telegram, and gives the decision of the owner back.

The daemon reads each decision in the store. An agent on this computer can also write to the store, so the bot signs the
decision. The app gives the key to the bot and to the daemon at its start. The key stays in memory. Never write it to a file.
"""
from __future__ import annotations

import hmac
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import cards
import handoff
from store import Store
from telegram_api import TelegramError

ORDERS = ("reply", "allow", "deny", "say")
KEPT_ORDERS = 20
LOOK_SECONDS = 1
LATE_SECONDS = 20  # The session takes a decision in one second. After this time, the owner must try again.
KEPT_CARDS = 50
WAKE_SECONDS = 5  # A session that runs starts with a message in this time, or it works already.
START_SECONDS = 45  # A start can take 20 seconds, and `claude agents` does not show a session during a part of it.
WAKES = 3
SENDERS = {"owner": "The owner says: ", "check": "The check session says. This is not an approval of the owner: "}
AGAIN = ("I did one or more of the open actions of this task, or I want to know what is left. If you have a record, look at each open "
         "action in the way that its field `seen` says. If not, look if the request is met. Then continue the task. Ask me before you "
         "change code. Write the record again.")
PUSH = "Push the work now. This is a new decision, also if I refused a push before."

_link: dict = {}  # "url" and "token" of the daemon, and "key".
_LOCK = threading.Lock()  # Three threads give orders: the app, the front desk and the main thread.


def _sign(store: Store, ask: str, order: dict) -> bool:
    """Give a decision to the daemon. Return False when the app did not give the key."""
    if not _link.get("key"):
        return False
    text = json.dumps(order)
    mac = hmac.new(_link["key"].encode(), f"{ask}\n{text}".encode(), "sha256").hexdigest()
    with _LOCK:
        kept = json.loads(store.get("session_orders") or "[]")
        store.set("session_orders", json.dumps([*kept, {"id": ask, "order": text, "mac": mac}][-KEPT_ORDERS:]))
    return True


def _say(store: Store, ask: str, text: str, sender: str = "owner") -> bool:
    return _sign(store, ask, {"do": "say", "text": SENDERS[sender] + text})


def from_app(store: Store, line: str) -> bool:
    """Do an order of the app about a session. Return False for each other order.

    The session waits, so the thread that reads the orders calls this at once, also during other work of the bot.
    """
    try:
        order = json.loads(line)
        do = order["do"]
        if do == "link":
            _link.update({name: str(order[name]) for name in ("url", "token", "key")})
        elif do == "say":
            _say(store, str(order["ask"]), str(order["note"]))
        elif do in ORDERS:
            answers = {str(int(index)): str(text) for index, text in (order.get("answers") or {}).items()}
            _sign(store, str(order["ask"]), {"do": do, "answers": answers, "text": str(order.get("note") or "")})
        else:
            return False
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
    return True


def task_state(number: int) -> dict:
    """Read the actions that the app permits now. Old buttons can stay on the phone."""
    return _read(f"/v0/ui/tasks/{number}") or {}


def states() -> dict[str, dict]:
    """Return what the app shows now for each task: its column, and one line. Return {} when the daemon does not answer."""
    return {item["id"]: {"column": item["column"], "note": item["note"]} for item in _read("/v0/ui/tasks", "tasks") or []}


def waiting() -> list[dict] | None:
    """Return all that waits for the owner. Return None when the daemon does not answer."""
    return _read("/v0/ui/asks", "asks")


def _read(path: str, name: str = "") -> list[dict] | dict | None:
    if not _link:
        return None
    request = urllib.request.Request(_link["url"] + path, headers={"Authorization": "Bearer " + _link["token"]})
    try:
        # A proxy of the owner is not for an address on this computer.
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=3) as reply:
            data = json.load(reply)
            return data[name] if name else data
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return None


def to_session(store: Store, number: int, text: str, sender: str = "check") -> bool:
    """Give a text to the session of a task that is idle after its report. Return False when it is not idle now."""
    asks = [item["session"]["ask"] for item in waiting() or [] if item["number"] == number]
    report = next((ask for ask in asks if ask and ask["kind"] == "report"), None)
    return report is not None and _say(store, report["id"], text, sender)


class Waker:
    """Starts sessions again for messages that wait. `repo_of` gives the folder of the repository of a task."""

    def __init__(self, repo_of, clock=time.time):
        self._repo_of, self._clock = repo_of, clock
        self._seen: dict[tuple[int, str], list] = {}  # Task and message: the time of the next try, and the number of tries.

    def look(self, store: Store) -> None:
        if (items := waiting()) is None:
            return
        found = {(item["number"], message["text"]) for item in items if (message := item["session"].get("message")) and not message["lost"]}
        self._seen = {key: self._seen.get(key) or [self._clock() + WAKE_SECONDS, 0] for key in found}
        for (number, _), plan in self._seen.items():
            if self._clock() < plan[0] or plan[1] == WAKES:
                continue
            plan[0] = self._clock() + WAKE_SECONDS
            session = store.draft(number)["draft"].get("session")
            if session and handoff.wake(self._repo_of(number), session):
                plan[:] = [self._clock() + START_SECONDS, plan[1] + 1]


class Phone:
    """The cards of the sessions in Telegram. One thread shows them, and the front desk gives the buttons and the texts."""

    def __init__(self, api, owner: int, folder: Path, clock=time.time):
        self.api, self.owner, self._folder, self._clock = api, owner, folder, clock
        self._lock = threading.RLock()
        self._open: dict[str, dict] = {}  # Id of the item: the item, its card, and the answers until now.
        self._lost: set[str] = set()  # Messages that the session did not take. The owner knows them.

    # The thread
    def run(self, ended: threading.Event) -> None:
        store = Store(self._folder)
        while not ended.wait(LOOK_SECONDS):
            try:
                if (items := waiting()) is not None:
                    self.show(store, items)
            except TelegramError:
                pass  # The next look tries again.
        store.close()

    def show(self, store: Store, items: list[dict]) -> None:
        """Show new items, and close the cards of the items that ended."""
        with self._lock:
            now = {item["session"]["ask"]["id"]: item for item in items if item["session"]["ask"]}
            old = json.loads(store.get("session_cards") or "{}")
            for name in [name for name in self._open if name not in now]:
                flow = self._open.pop(name)
                self._edit(flow, cards.session_closed(flow["item"], flow.get("words", "")), None)
            for name, item in now.items():
                if name not in self._open and cards.session_is_news(item):
                    # After a new start of the bot, the card is there already.
                    self._open[name] = {"item": item, "given": {}, "picked": [], "sent": 0.0, "card": old.get(name, 0), "shown": None}
                if flow := self._open.get(name):
                    self._refresh(name, flow, item)
            for name in [name for name in old if name not in now and name not in self._open]:
                del old[name]
            new = dict(list({**old, **{name: flow["card"] for name, flow in self._open.items()}}.items())[-KEPT_CARDS:])
            if json.dumps(new) != (store.get("session_cards") or "{}"):
                store.set("session_cards", json.dumps(new))
            for item in items:
                message = item["session"].get("message") or {}
                if message.get("lost") and (mark := f"{item['id']}:{message['text']}") not in self._lost:
                    self._lost.add(mark)
                    self._send(cards.session_lost(item, message["text"]))

    def _refresh(self, name: str, flow: dict, item: dict) -> None:
        checked = cards.check_runs(flow["item"]) and not cards.check_runs(item)
        flow["item"] = item
        if flow["sent"] and self._clock() - flow["sent"] < LATE_SECONDS:
            return
        late, flow["sent"] = bool(flow["sent"]), 0.0
        if late:
            flow["late"] = True
        text = cards.session_card(item, flow["given"], flow["picked"], bool(flow.get("late")))
        keys = cards.session_buttons(name, item, flow["given"], flow["picked"])
        if checked and flow["card"]:  # A changed message makes no sound, and the result of the check is news.
            self._quietly("deleteMessage", message_id=flow["card"])
            flow["card"] = 0
        if not flow["card"]:
            if cards.session_file(item):
                self.api.send_file(self.owner, f"{item['id']}-{item['session']['ask']['kind']}.md", item["session"]["ask"]["text"].encode())
            flow["card"] = self._send(text, keys)
            flow["shown"] = (text, keys)
        elif (text, keys) != flow["shown"]:
            self._edit(flow, text, keys)

    # Telegram
    def _send(self, text: str, keys: dict | None = None) -> int:
        return self.api.call("sendMessage", chat_id=self.owner, text=text, parse_mode="HTML", **({"reply_markup": keys} if keys else {}))["message_id"]

    def _edit(self, flow: dict, text: str, keys: dict | None) -> None:
        flow["shown"] = (text, keys)
        if flow["card"]:
            self._quietly("editMessageText", message_id=flow["card"], text=text, parse_mode="HTML", reply_markup=keys or {"inline_keyboard": []})

    def _quietly(self, method: str, **values) -> None:
        try:
            self.api.call(method, chat_id=self.owner, **values)
        except TelegramError as error:
            if not error.permanent:
                raise

    # The front desk
    def button(self, store: Store, value: str) -> str:
        """Use a button of a card. Return "type" when the next text of the owner is for this card, or "closed"."""
        name, action, choice = (value.split(":") + ["", ""])[:3]
        with self._lock:
            flow = self._open.get(name)
            if flow is None or flow["sent"]:
                return "closed"
            item, ask = flow["item"], flow["item"]["session"]["ask"]
            if action == "type":
                return "type"
            if action in ("allow", "deny") and ask["kind"] in ("plan", "permission"):
                if action == "allow" and cards.push_waits(item):
                    return "closed"
                return self._decide(store, name, flow, {"do": action}, cards.SAID[ask["kind"], action])
            if action == "push" and ask["kind"] == "report" and cards.can_push(item):
                return self._decide(store, name, flow, {"do": "say", "text": PUSH}, PUSH)
            if action == "again" and ask["kind"] == "report" and cards.can_look_again(item):
                return self._decide(store, name, flow, {"do": "say", "text": AGAIN}, AGAIN)
            if ask["kind"] != "question":
                return "closed"
            return self._pick(store, name, flow, action, choice)

    def _pick(self, store: Store, name: str, flow: dict, action: str, choice: str) -> str:
        """Use a ready answer of a question. With more than one permitted answer, "ok" ends the choice."""
        question = cards.session_question(flow["item"], flow["given"])
        labels = [option["label"] for option in question.get("options") or []]
        if action == "decide":
            return self._answer(store, name, flow, "")
        if action == "ok" and flow["picked"]:
            return self._answer(store, name, flow, ", ".join(labels[at] for at in sorted(flow["picked"])))
        if action != "o" or not choice.isdigit() or int(choice) >= len(labels):
            return "closed"
        if not question.get("multiSelect"):
            return self._answer(store, name, flow, labels[int(choice)])
        flow["picked"] = sorted(set(flow["picked"]) ^ {int(choice)})
        self._refresh_now(name, flow)
        return ""

    def _refresh_now(self, name: str, flow: dict) -> None:
        self._edit(flow, cards.session_card(flow["item"], flow["given"], flow["picked"]),
                   cards.session_buttons(name, flow["item"], flow["given"], flow["picked"]))

    def _answer(self, store: Store, name: str, flow: dict, text: str) -> str:
        flow["given"][str(len(flow["given"]))], flow["picked"] = text, []
        if len(flow["given"]) < len(flow["item"]["session"]["ask"]["questions"]):
            self._refresh_now(name, flow)
            return ""
        given, flow["given"] = flow["given"], {}
        return self._decide(store, name, flow, {"do": "reply", "answers": given}, "; ".join(words or "You decide" for words in given.values()))

    def _decide(self, store: Store, name: str, flow: dict, order: dict, words: str) -> str:
        """Show the decision at once, then give it to the session. After an error, the card comes back."""
        flow.update(sent=self._clock(), words=words, late=False)
        good = _say(store, name, order["text"]) if order["do"] == "say" else _sign(store, name, order)
        if not good:
            flow.update(sent=0.0, late=True)
            self._refresh_now(name, flow)
            return "closed"
        self._edit(flow, cards.session_closed(flow["item"], words), None)
        return ""

    def of_card(self, card: int) -> str:
        """Return the item of a card, or ""."""
        with self._lock:
            return next((name for name, flow in self._open.items() if card and flow["card"] == card), "")

    def typed(self, store: Store, name: str, text: str) -> bool:
        """Use a text of the owner for an item: an answer, a change of the plan, a reason, or the next message."""
        with self._lock:
            flow = self._open.get(name)
            if flow is None or flow["sent"]:
                return False
            kind = flow["item"]["session"]["ask"]["kind"]
            if kind == "question":
                self._answer(store, name, flow, text)
            elif kind == "report":
                self._decide(store, name, flow, {"do": "say", "text": text}, text)
            else:
                self._decide(store, name, flow, {"do": "deny", "text": text}, text)
            return True
