"""The front desk of the bot. It answers the phone at once, also while a long step runs. Standard library only.

A step can take some minutes, and the bot does one job at a time. The desk runs in the thread that waits
for Telegram. It keeps each update in the store, and it does only what needs no model and no repository:
  - it asks what new messages are for,
  - it answers the commands,
  - it says that a pressed button waits for the present job,
  - it shows what the bot does now, and the list of tasks,
  - it goes through the open questions of a task with the owner, or lists the questions of all tasks,
  - it keeps a question to Claude for the thread that answers (talk.py),
  - it gives a decision of the owner to a session of Claude Code (sessions.py).
"""
from __future__ import annotations

import json
import re
import time

import board
import cards
import combine
import forms
import gather
import questions
import sessions
import talk
from pipeline import file_mark
from store import Store
from telegram_api import TelegramError

TYPE_SECONDS = 600  # Time to type a text after the button that asks for it.
TEXT_FILES = (".txt", ".md", ".log", ".csv", ".json")
LONGEST_FILE = 200_000  # Bytes of a text file that the bot reads.
FORWARD_SECONDS = 60  # The parts of a forwarded reply come one after the other.
MOST_ANSWERS = 3  # Tasks that the question about new messages offers.


COMMAND = re.compile(r"(/[a-z0-9_]{1,32})(@\w+)?(\s|$)", re.IGNORECASE)


def command(text: str) -> str:
    """Return the command at the start of a message, or "". A path, for example /api/users, is not a command."""
    found = COMMAND.match(text)
    return found[1].lower() if found else ""


def content(message: dict) -> str:
    """Return what the bot can use in a message: "text", "picture", "file" or ""."""
    document = message.get("document", {})
    if message.get("photo") or document.get("mime_type", "").startswith("image/"):
        return "picture"
    if document and not message.get("animation"):  # Telegram also gives a document for an animation.
        return "file"
    return "text" if message.get("text") or message.get("caption") else ""


def load(api, message: dict) -> tuple[str, bytes | None, list[tuple[str, bytes]]]:
    """Return the text, the picture and the files of a message.

    The bot reads a short text file and the form in a package of the page. The session of the task gets all files.
    """
    text, kind, document = message.get("text") or message.get("caption") or "", content(message), message.get("document", {})
    if kind == "picture":  # The last size of a photo is the largest.
        return text, api.download((message["photo"][-1] if message.get("photo") else document)["file_id"]), []
    if kind != "file":
        return text, None, []
    name, data = " ".join(document.get("file_name", "").split()) or "file", api.download(document["file_id"])
    if name.lower().endswith(".zip") and (package := forms.unpack(data)):
        if forms.parse(text)[0]:
            text = ""  # The receiver puts the start of the same form below the package.
        return f"{text}\n{package[0]}".strip(), None, package[1]
    words = data.decode("utf-8", errors="replace") if name.lower().endswith(TEXT_FILES) and len(data) <= LONGEST_FILE else ""
    return f"{text}\n{file_mark(name)}\n{words}".strip(), None, [(name, data)]


class Desk:
    """`api` can be None: the app works without Telegram. Each thread needs a `Desk` with a store of its own."""

    def __init__(self, api, store: Store, owner: int, clock=time.time, phone=None):
        self.api, self.store, self.owner, self._clock = api, store, owner, clock
        self._phone = phone  # The cards of the sessions (sessions.py). Only the desk that gets the updates has it.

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
                if action in self.BUTTONS:
                    self._quietly("answerCallbackQuery", callback_query_id=query["id"])
                    getattr(self, self.BUTTONS[action])(value, query.get("message", {}).get("message_id", 0))
                    continue
                if work:
                    self._quietly("answerCallbackQuery", callback_query_id=query["id"], text=cards.later(work))
                    query["answered"] = True
                kept.append(update)
            elif (revision := self._revision_reply(message)):
                kept.append({**update, "revision": revision})
            elif not self._answer_now(message, update["update_id"]):
                kept.append(update)
                asks = asks or (content(message) != "" and not self._answers_a_card(message))
        self.store.keep_news(kept, updates[-1]["update_id"] + 1 if updates else 0)
        if asks and self.many():
            self.offer()

    BUTTONS = {"card": "_show", "list": "_turn", "revise": "_revise", "q": "_question", "qpick": "_pick", "qtype": "_type", "qcopy": "_copy",
               "qlist": "_list_questions", "qall": "_type_all", "qreview": "review", "talkrest": "_rest",
               "talk": "_ask_inbox", "talkagain": "_ask_again", "talkrepo": "_ask_repo", "talktask": "_to_inbox", "s": "_session", "with": "_combine_with"}

    def _answer_now(self, message: dict, update_id: int) -> bool:
        """Answer a message that needs no work of the bot. Return False for the other messages."""
        text = (message.get("text") or "").strip()
        name = "" if "forward_origin" in message else command(text)  # Another person does not give commands.
        if name == "/tasks" or text == cards.SHOW_TASKS:
            self.status()
        elif name in ("/start", "/help"):
            self._send(cards.HELP, reply_markup=cards.KEYBOARD if name == "/start" else cards.help_buttons())
        elif name:
            self._send(cards.NO_COMMAND)
        elif not text:
            return False
        else:
            return self._typed(text, message, update_id)
        return True

    def _typed(self, text: str, message: dict, update_id: int) -> bool:
        """Use a typed text as an answer or as a question to Claude. Return False when it is work."""
        card, forwarded = message.get("reply_to_message", {}).get("message_id", 0), "forward_origin" in message
        waits, self_made = self._expected(), not forwarded
        if waits.get("forwarded") and self_made:
            waits = {}  # Only the other parts of the forwarded reply belong to it.
        name = self._phone.of_card(card) if self._phone else ""
        if self_made and (name := name or (waits.get("ask", "") if waits.get("for") == "session" else "")):
            if not self._phone.typed(self.store, name, text):
                self._send(cards.SESSION_CLOSED)
        elif place := questions.by_card(self.store, card):
            self._own_answer(*place, text)
        elif (card and card in json.loads(self.store.get("list_cards") or "[]")) or waits.get("for") == "answers":
            self._all_answers(text, message, update_id)
            if forwarded:
                self._expect({"for": "answers", "forwarded": True}, FORWARD_SECONDS)
                return True
        elif card and (row := self.store.talk_by_card(card)):
            self._ask(text, message, update_id, sure=True, after=row["number"])
        elif card and (row := self.store.by_card(card)) and row["state"] == "working" and row["draft"].get("live"):
            return False
        elif card and self_made and talk.is_question(text) and (key := self._key_of_card(card)):
            row = board.find(self.store, key)
            self._ask(text, message, update_id, sure=True, about=row["id"], key=key, change=board.is_open(row))
        elif card and self._answers_a_card(message):
            return False
        elif waits.get("for") == "answer" and self_made:
            self._own_answer(waits["key"], waits["index"], text)
        elif self_made and talk.wants_list(text):
            self.status()
        elif self_made and self.store.get("list_cards") and gather.quick(text, gather.with_answers(self.store)):
            self._all_answers(text, message, update_id)
        elif self_made and len(text) <= talk.LONGEST_TYPED and (item := self._named_task(text)):
            # Only the owner knows the ids, so this is not a message of the requester.
            self._ask(text, message, update_id, sure=True, about=item["id"], key=item["key"], change=item["key"][0] == "d"
                      and board.is_open(board.find(self.store, item["key"])))
        elif self_made and talk.is_question(text):
            self._ask(text, message, update_id)
        else:
            return False
        self._expect({})
        return True

    def _named_task(self, text: str) -> dict | None:
        """Return the open task that a text names, if it is only one."""
        names = talk.named(text, self.store)
        found = [item for item in board.open_work(self.store) if item["id"] in names]
        return found[0] if len(names) == len(found) == 1 else None

    def _expect(self, what: dict, seconds: float = TYPE_SECONDS) -> None:
        """Remember what the next text of the owner is for."""
        self.store.set("expects", json.dumps(dict(what, until=self._clock() + seconds)) if what else "")

    def _expected(self) -> dict:
        what = json.loads(self.store.get("expects") or "{}")
        return what if what.get("until", 0) > self._clock() else {}

    def _key_of_card(self, card: int) -> str:
        """Return the key of the task of a card. A reply to the card of an errand is always for the errand."""
        row = self.store.by_card(card)
        return f"d{row['number']}" if row else ""

    def _answers_a_card(self, message: dict) -> bool:
        card = message.get("reply_to_message", {}).get("message_id")
        return bool(card) and any(find(card) for find in (self.store.by_card, self.store.errand_by_card))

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
        new = [update["message"] for update in self.store.news() if "message" in update and "revision" not in update and self.mine(update)]
        return self.store.waiting_count() + sum(
            content(message) != "" and not self._answers_a_card(message) for message in new)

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
        found = [(f"todraft:{row['number']}", f"{row['id']}: {row['draft']['title']}")
                 for row in reversed(self.store.open_drafts()) if row["state"] == "draft" and row["draft"]["questions"]]
        return found[:MOST_ANSWERS]

    # State
    def status(self, page: int = 0, old: int = 0) -> None:
        """Say what the bot does now and what waits for the owner. The state of a session comes from the daemon."""
        work = json.loads(self.store.get("work") or "{}")
        held = json.loads(self.store.get("held", "[]"))
        tasks = board.open_work(self.store, sessions.states()) + board.closed_work(self.store)
        text, keys = cards.status(work, self._clock(), tasks, held, self._count() if self.many() else 0, page)
        if not old or self._quietly("editMessageText", chat_id=self.owner, message_id=old, text=text, reply_markup=keys) is None:
            self._send(text, reply_markup=keys)

    def _turn(self, value: str, card: int) -> None:
        self.status(int(value), card)

    def _show(self, value: str, _card: int = 0) -> None:
        """Send a card again, below the newest message."""
        kind, number = value[:1], int(value[1:]) if value[1:].isdigit() else 0
        if kind == "d" and self.store.draft(number):
            self.post_card(number, self._quietly)
        elif kind == "n" and self.store.errand(number):
            self.post_errand(number, self._quietly)

    def _combine_with(self, value: str, _card: int = 0) -> None:
        """Ask which tasks go into this one. A task from the same chat is first."""
        row = self.store.draft(int(value))
        others = combine.others(self.store, row)
        if not others:
            self._send(cards.CLOSED)
            return
        same_chat = sum(other["batch"] == row["batch"] for other in others)
        self._send(cards.COMBINE_WITH.format(id=row["id"]), reply_markup=cards.combine_buttons(row, others, same_chat))

    # The open questions of a task, one at a time
    def _question(self, value: str, card: int, new: bool = False) -> None:
        """Show one question in the place of the one before. After the last one, show the list of answers."""
        key, index = value.split(":")[0], int(value.split(":")[1])
        row = board.find(self.store, key)
        if not board.is_open(row) or not (count := len(board.questions(row))):
            self._send(cards.CLOSED)
            return
        answers = questions.given(self.store, key)
        text, keys = (cards.question(row, key, index, answers) if index < count else cards.answers_card(row, key, answers))
        shown = questions.shown(self.store, key)
        if new or not card or card != shown:
            if shown:
                self._quietly("deleteMessage", chat_id=self.owner, message_id=shown)
            card = (self._quietly("sendMessage", chat_id=self.owner, text=text, parse_mode="HTML", reply_markup=keys) or {}).get("message_id", 0)
        else:
            self._quietly("editMessageText", chat_id=self.owner, message_id=card, text=text, parse_mode="HTML", reply_markup=keys)
        questions.show(self.store, key, min(index, count - 1), card)

    def _pick(self, value: str, card: int) -> None:
        key, index, choice = value.split(":")
        row = board.find(self.store, key)
        items = board.questions(row) if board.is_open(row) else []
        if int(index) < len(items):
            options = items[int(index)].get("options") or []
            if choice in (questions.DECIDE, questions.REQUESTER):
                questions.give(self.store, key, int(index), choice)
            elif int(choice) < len(options):
                questions.give(self.store, key, int(index), questions.OPTION, options[int(choice)])
        self._question(f"{key}:{int(index) + 1}", card)

    def _type(self, value: str, _card: int) -> None:
        key, index = value.split(":")
        self._expect({"for": "answer", "key": key, "index": int(index)})
        self._send(cards.TYPE_ANSWER)

    def _revise(self, value: str, _card: int) -> None:
        number, _, token = value.partition(":")
        row = self.store.draft(int(number)) if number.isdigit() else None
        if not row or row["state"] != "working" or not token or cards.check_key(row["draft"].get("verify") or {}) != token:
            self._send(cards.REFUSED["stale_check"])
            return
        sent = self._send(f"{row['id']} · Reply with the changes you want. The task will return to Work.",
                          reply_markup={"force_reply": True, "selective": True})
        if sent:
            prompts = json.loads(self.store.get("revision_prompts") or "{}")
            prompts[str(sent["message_id"])] = value
            self.store.set("revision_prompts", json.dumps(dict(list(prompts.items())[-30:])))

    def _revision_reply(self, message: dict) -> str:
        """Only an explicit reply can send a change request to this task."""
        card = message.get("reply_to_message", {}).get("message_id")
        if not card or "forward_origin" in message or not message.get("text", "").strip():
            return ""
        return json.loads(self.store.get("revision_prompts") or "{}").get(str(card), "")

    def _session(self, value: str, _card: int) -> None:
        """Use a button on the card of a session."""
        result = self._phone.button(self.store, value) if self._phone else "closed"
        if result == "type":
            self._expect({"for": "session", "ask": value.split(":")[0]})
            self._send(cards.TYPE_ANSWER)
        elif result:
            self._send(cards.SESSION_CLOSED)

    def _own_answer(self, key: str, index: int, text: str) -> None:
        questions.give(self.store, key, index, questions.OWN, text)
        self._question(f"{key}:{index + 1}", 0, new=True)

    def _copy(self, key: str, _card: int) -> None:
        """Give the questions that the owner left for the requester, as a text to copy."""
        row = board.find(self.store, key)
        if board.is_open(row) and (found := questions.to_requester(row, questions.given(self.store, key))):
            self._send(cards.to_copy(cards.ASK_BOSS, "\n".join(found)), parse_mode="HTML")

    # The questions of all tasks in one list, and one reply for them
    def _list_questions(self, _value: str = "", _card: int = 0) -> None:
        items = gather.with_answers(self.store)
        if not items:
            self._send(cards.NO_OPEN)
            return
        sent = [self._send(page) for page in cards.question_list(items)]
        sent.append(self._send(cards.LIST_END, reply_markup=cards.list_buttons(bool(gather.ready(items)))))
        self.store.set("list_cards", json.dumps([one["message_id"] for one in sent if one]))

    def _type_all(self, _value: str, _card: int) -> None:
        self._expect({"for": "answers"})
        self._send(cards.TYPE_ALL)

    def _all_answers(self, text: str, message: dict, update_id: int | None) -> None:
        """Use one text as the answers to many questions. A short form such as "1a 2b" needs no model."""
        if found := gather.quick(text, gather.with_answers(self.store)):
            for item, option in found:
                questions.give(self.store, item["key"], item["index"], questions.OPTION, option)
            self.review()
        else:
            self._ask(text, message, update_id, sure=True, answers=True)

    def review(self, _value: str = "", _card: int = 0, row: dict | None = None) -> None:
        """Show all answers that wait. The owner sends them with a button."""
        items = gather.with_answers(self.store)
        if not items:
            self._send(cards.NO_OPEN)
            return
        text, keys = cards.review(items, gather.ready(items), row)
        old, sent = self.store.get("review"), self._send(text, parse_mode="HTML", reply_markup=keys)
        if sent:
            if old.isdigit():
                self._quietly("deleteMessage", chat_id=self.owner, message_id=int(old))
            self.store.set("review", str(sent["message_id"]))
            others = [card for card in json.loads(self.store.get("list_cards") or "[]") if str(card) != old]
            self.store.set("list_cards", json.dumps([*others, sent["message_id"]]))

    def _rest(self, value: str, _card: int) -> None:
        """Use the part of a reply that answered no question as a new message."""
        if (row := self.store.talk(int(value))) and row.get("not_used"):
            self.store.add_item(row["not_used"], None)
            self.offer()

    # Questions to Claude. The thread of talk.py answers them with a desk of its own.
    def _ask(self, text: str, message: dict, update_id: int | None, **more) -> None:
        talk.add(self.store, text, update_id, message=message.get("message_id", 0), **more)

    def _ask_inbox(self, value: str, _card: int) -> None:
        """Take the new messages as one question, or as the answers to the open questions. The bot can have some of them in the store only as updates."""
        items = self.store.waiting()
        news = [update for update in self.store.news() if "message" in update and "revision" not in update and self.mine(update)
                and content(update["message"]) == "text" and not self._answers_a_card(update["message"])]
        words = [item["text"] for item in items] + [update["message"].get("text", "") for update in news]
        pictures = [item["id"] for item in items if item["picture"]]
        self.close_offer()
        if not items and not news:
            self._send(cards.CLOSED)
            return
        self.store.close_items([item["id"] for item in items])
        for update in news:
            self.store.drop_news(update["update_id"])
        self._ask("\n".join(filter(None, words)) or ("" if value == "answers" else "Ảnh này nói gì?"), {}, None, sure=True, pictures=pictures, answers=value == "answers")

    def _ask_again(self, value: str, card: int) -> None:
        if talk.again(self.store, int(value)) and card:
            self._quietly("deleteMessage", chat_id=self.owner, message_id=card)

    def _ask_repo(self, value: str, card: int) -> None:
        number, _, name = value.partition(":")
        if talk.again(self.store, int(number), chosen=name, ask_repo=None) and card:
            self._quietly("deleteMessage", chat_id=self.owner, message_id=card)

    def _to_inbox(self, value: str, _card: int) -> None:
        """Use a message as work, although the bot took it as a question."""
        if row := self.store.talk(int(value)):
            self.store.add_item(row["question"], None)
            self.offer()

    def thinks(self) -> None:
        if self.api is not None:
            self._quietly("sendChatAction", chat_id=self.owner, action="typing")

    def reads_code(self, number: int, repo: str) -> None:
        """Say that this answer needs more time. The answer comes in the place of this message."""
        if self.api is not None and not self.store.talk(number).get("order"):
            sent = self._send(cards.READS_CODE.format(repo=repo), disable_notification=True)
            self.store.set_talk_card(number, sent["message_id"] if sent else 0)

    def post_talk(self, number: int) -> None:
        """Send an answer. The answer to a question from the app is in the app only."""
        row = self.store.talk(number)
        if self.api is None or row.get("order"):
            return
        if row["card"]:
            self._quietly("deleteMessage", chat_id=self.owner, message_id=row["card"])
        if row["state"] == "done" and row["look"] in ("answers", "questions"):
            self.review(row=row) if row["look"] == "answers" else self._list_questions()
            return
        named = {item["id"]: item for item in board.open_work(self.store) + board.closed_work(self.store)}
        tasks = [named[name] for name in row.get("tasks", []) if name in named]
        below = {"reply_parameters": {"message_id": row["message"], "allow_sending_without_reply": True}} if row.get("message") else {}
        repos = json.loads(self.store.get("repos", "[]"))
        sent = self._send(cards.talk(row), reply_markup=cards.talk_buttons(row, tasks, repos), link_preview_options={"is_disabled": True}, **below)
        self.store.set_talk_card(number, sent["message_id"] if sent else 0)

    # Cards. `call` does the request, so the bot can keep a card that it cannot send now.
    def row(self, number: int) -> dict:
        row = self.store.draft(number)
        current = sessions.task_state(number) if row["state"] == "working" else {}
        chat = row["draft"].get("live") or {}
        result = self.store.db.execute("SELECT answer FROM conversation WHERE id=? AND draft=? AND state='done'",
                                       (chat.get("turn"), number)).fetchone()
        return dict(row, providers=json.loads(self.store.get("providers") or "[]"), reply=result[0] if result else "",
                    can_check=current.get("can_check"), repeats=self.store.repeats(number), can_move=self.many(),
                    can_combine=bool(combine.others(self.store, row)),
                    attached=self.store.count_attached(number))

    def _post(self, call, text: str, keys: dict, keep) -> None:
        sent = call("sendMessage", chat_id=self.owner, text=text, parse_mode="HTML", reply_markup=keys)
        if sent:
            keep(sent["message_id"])

    def post_card(self, number: int, call) -> None:
        row = self.row(number)
        self._post(call, cards.card(row), cards.buttons(row), lambda card: self.store.set_card(number, card))

    def post_errand(self, number: int, call) -> None:
        row = self.store.errand(number)
        self._post(call, cards.errand_card(row), cards.errand_buttons(row),
                   lambda card: self.store.set_errand_card(number, card))
