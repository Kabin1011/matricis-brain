"""The requester: a second person, for example the owner's boss, who sends work to the bot and answers questions about it.
Standard library only.

A requester decides nothing. This module does not get the bot, so no message of a requester can reach an action of the
owner. It writes three things only:
  - the messages, in an inbox apart from the one of the owner,
  - an answer that waits for the owner (questions.py), and never in the place of an answer of the owner,
  - its own setting, with the people and the last question of each one.
A task changes only when the owner sends the answers. A requester sees the questions of the own requests, and nothing else.

The owner adds a person with a link that works one time. The main thread of the bot does all of this work.
"""
from __future__ import annotations

import json
import secrets
import time

import board
import cards
import questions
from desk import read
from store import Store
from telegram_api import TelegramError

INVITE_SECONDS = 24 * 3600
QUIET_SECONDS = 60  # The requester stopped sending. One reading for some messages costs less than one for each.
AGAIN_SECONDS = 1800  # After an error, for example a usage limit, or when Telegram refuses a message.
LONGEST_ANSWER = 3000  # The owner must see the full answer in one message.

# For the owner. The names of the buttons are in English (D-035).
PEOPLE = ("Người có thể gửi yêu cầu cho bot, ví dụ sếp của bạn. Họ chỉ gửi yêu cầu và trả lời câu hỏi về yêu cầu của mình. "
          "Họ không thấy task, kế hoạch hay code, và không duyệt được gì.\n\n{list}")
NOBODY = "Chưa có ai."
INVITE = ("Gửi tin dưới cho người bạn muốn thêm. Link dùng một lần, hết hạn sau 24 giờ. Ai mở link trước thì người đó được thêm, "
          "nên đừng gửi vào nhóm. Yêu cầu của họ vào repo {repo}.")
INVITATION = "Bấm link này rồi bấm Start để gửi yêu cầu công việc cho tôi qua Telegram:\n{link}"
JOINED = "{name} đã vào bot. Yêu cầu của họ vào repo {repo}. Nếu không đúng người, bấm Remove."
REMOVED = "Đã xoá {name}. Bot không trả lời người này nữa. Các task đã có vẫn còn."
ANSWERED = "{name} trả lời {id}.\n\n{question}\n→ {answer}\n\nTask chưa đổi. Xem rồi bấm Send answers để dùng."
NOT_READ = "Chưa đọc được tin của {name}: {error}\nTin vẫn còn, tôi tự thử lại sau."
# For the requester.
WELCOME = ("Chào {name}. Nhắn yêu cầu công việc vào đây: chữ, ảnh chụp màn hình hoặc file chữ. "
           "Nếu có chỗ chưa rõ, tôi hỏi lại ngay tại đây.\n\nMọi yêu cầu được xem lại trước khi làm.")
GOT = "Đã nhận. Còn gì thì cứ gửi tiếp."
GOT_WITH_QUESTION = "Đã nhận như một yêu cầu mới. Nếu đây là câu trả lời cho câu hỏi ở trên, bấm nút dưới."
THIS_ANSWERS = "This is the answer"
KEPT = "Đã ghi {n} yêu cầu và chuyển để xem lại."
NO_REQUEST = "Tôi chưa thấy yêu cầu nào trong tin vừa rồi. Bạn nói rõ hơn cần làm gì nhé."
QUESTION = "Về yêu cầu của bạn: “{about}”\n\n{question}"
EMPTY_FIELD = "Mẫu còn thiếu mục: {name}"
CHOOSE = "Bấm một lựa chọn, hoặc reply tin này để trả lời theo ý khác."
REPLY = "Reply tin này để trả lời."
IN_WORDS = "Bạn trả lời câu hỏi này bằng chữ nhé."
THANKS = "Đã ghi câu trả lời. Cảm ơn bạn."
NOT_OPEN = "Câu hỏi này không cần trả lời nữa."


def _button(text: str, data: str) -> list[dict]:
    return [{"text": text, "callback_data": data}]


class Requesters:
    """`tell` sends a message to the owner."""

    def __init__(self, api, store: Store, clock, tell):
        self._api, self._store, self._clock, self._tell = api, store, clock, tell

    def _state(self) -> dict:
        return json.loads(self._store.get("requesters") or '{"invite": {}, "people": {}}')

    def _save(self, state: dict) -> None:
        self._store.set("requesters", json.dumps(state))

    def _keep(self, person: dict) -> None:
        state = self._state()
        state["people"][str(person["id"])] = person
        self._save(state)

    def _send(self, person: dict, text: str, **extra) -> int:
        """Send a message to a requester. Return 0 when it fails: the owner and the work do not wait for this person."""
        try:
            return self._api.call("sendMessage", chat_id=person["id"], text=text[:cards.LIMIT], **extra)["message_id"]
        except TelegramError:
            return 0

    # Orders of the owner
    def button(self, value: str, repos: list[str]) -> None:
        """Use a button of the owner: the list of people, a new link, or the end of the access of one person."""
        action, _, name = value.partition(":")
        if action == "invite" and name in repos:
            self._invite(name)
        elif action == "remove":
            self._remove(name)
        else:
            people = self._state()["people"].values()
            keys = [_button(f"Invite for {repo}", f"people:invite:{repo}") for repo in repos]
            keys += [_button(f"Remove {person['name']}", f"people:remove:{person['id']}") for person in people]
            text = "\n".join(f"• {person['name']}: {person['repo']}" for person in people) or NOBODY
            self._tell(PEOPLE.format(list=text), reply_markup={"inline_keyboard": keys})

    def _invite(self, repo: str) -> None:
        name, code = self._api.call("getMe")["username"], secrets.token_urlsafe(24)
        # A new link ends the one before it.
        self._save({**self._state(), "invite": {"code": code, "repo": repo, "until": self._clock() + INVITE_SECONDS}})
        self._tell(INVITE.format(repo=repo))
        self._tell(INVITATION.format(link=f"https://t.me/{name}?start={code}"), link_preview_options={"is_disabled": True})

    def _remove(self, key: str) -> None:
        state = self._state()
        if person := state["people"].pop(key, None):
            self._save(state)
            self._store.close_items([item["id"] for item in self._store.waiting(person["id"])])
            self._tell(REMOVED.format(name=person["name"]))

    # Messages of the requester
    def take(self, update: dict) -> bool:
        """Use an update of a requester. Return False for a stranger, who gets no reply."""
        query = update.get("callback_query")
        message = (query or update).get("message", {})
        sender = (query or message).get("from", {})
        if message.get("chat", {}).get("type") != "private":
            return False
        person = self._state()["people"].get(str(sender.get("id")))
        if person is None:
            return query is None and self._join(sender, message.get("text", ""))
        if query:
            self._tap(person, query, message.get("message_id", 0))
        else:
            self._message(person, message, update["update_id"])
        return True

    def _join(self, sender: dict, text: str) -> bool:
        state = self._state()
        invite, (command, _, code) = state["invite"], text.strip().partition(" ")
        if (command != "/start" or not invite or invite["until"] < self._clock()
                or not secrets.compare_digest(code.encode(), invite["code"].encode())):
            return False
        name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")]))[:40] or str(sender["id"])
        person = {"id": sender["id"], "name": name, "repo": invite["repo"], "read_at": 0, "asked": None, "answers": []}
        self._save({"invite": {}, "people": {**state["people"], str(sender["id"]): person}})
        self._send(person, WELCOME.format(name=name))
        self._tell(JOINED.format(name=name, repo=invite["repo"]),
                   reply_markup={"inline_keyboard": [_button(f"Remove {name}", f"people:remove:{person['id']}")]})
        return True

    def _message(self, person: dict, message: dict, update_id: int) -> None:
        if message.get("text", "").startswith("/start"):
            self._send(person, WELCOME.format(name=person["name"]))
            return
        asked, card = person["asked"], message.get("reply_to_message", {}).get("message_id")
        if asked and card == asked["card"]:
            if words := message.get("text", "").strip():
                self._answer(person, questions.OWN, words)
            else:
                self._send(person, IN_WORDS)
            return
        try:
            text, picture, unread = read(self._api, message)
        except TelegramError as error:
            if not error.permanent:
                raise
            self._send(person, cards.NOT_LOADED)
            return
        if unread:
            self._send(person, cards.CANNOT_READ[unread])
        if not text and not picture:
            return
        first = not self._store.waiting(person["id"])
        self._store.add_item(text, picture, update_id, person["id"])
        self._keep({**person, "read_at": self._clock() + QUIET_SECONDS})
        if asked and text and not picture:
            self._send(person, GOT_WITH_QUESTION, reply_markup={"inline_keyboard": [_button(THIS_ANSWERS, "answer:inbox")]})
        elif first:
            self._send(person, GOT)

    def _tap(self, person: dict, query: dict, card: int) -> None:
        try:
            self._api.call("answerCallbackQuery", callback_query_id=query["id"])
        except TelegramError:
            pass  # Telegram shows a waiting sign for some seconds only.
        asked, value = person["asked"], query.get("data", "").removeprefix("answer:")
        if value == "inbox" and asked:
            items = self._store.waiting(person["id"])
            if words := "\n".join(item["text"] for item in items if item["text"]):
                self._store.close_items([item["id"] for item in items])
                self._answer(person, questions.OWN, words)
                return
        elif asked and card == asked["card"] and value.isdigit() and int(value) < len(asked["options"]):
            self._answer(person, questions.OPTION, asked["options"][int(value)])
            return
        self._send(person, NOT_OPEN)

    # Questions
    def _place(self, asked: dict) -> tuple[dict, str, int] | None:
        """Return the task, its key and the number of a question. Return None when it is closed or the owner answered it."""
        row = self._store.draft(self._store.last_version(asked["draft"]))
        if not board.is_open(row):
            return None
        key = f"d{row['number']}"
        given = questions.given(self._store, key)
        return next(((row, key, index) for index, item in enumerate(board.questions(row)) if item["text"] == asked["text"]
                     and given.get(index, {}).get("kind", questions.REQUESTER) == questions.REQUESTER), None)

    def _answer(self, person: dict, kind: str, words: str) -> None:
        asked, words = person["asked"], words[:LONGEST_ANSWER]
        place = self._place(asked)
        answers = person["answers"]
        if place:
            row, key, index = place
            questions.give(self._store, key, index, kind, words, by=person["name"])
            answers = [old for old in answers if not _same(old, asked)] + [{**asked, "kind": kind, "words": words}]
            count = len(board.questions(row))
            self._tell(ANSWERED.format(name=person["name"], id=row["id"], question=asked["text"], answer=words),
                       reply_markup={"inline_keyboard": [_button("See the answers", f"q:{key}:{count}")]})
        self._send(person, THANKS if place else NOT_OPEN)
        self._keep({**person, "asked": None, "answers": answers})

    def ask(self) -> None:
        """Send the next open question to each requester. There is one at a time, so that a reply has one meaning."""
        for person in list(self._state()["people"].values()):
            if person["asked"] and self._place(person["asked"]):
                continue
            if person["asked"]:  # The owner answered it, or closed the task.
                self._send(person, NOT_OPEN, reply_parameters={"message_id": person["asked"]["card"], "allow_sending_without_reply": True})
                self._keep(person := {**person, "asked": None})
            if person.get("ask_at", 0) <= self._clock():
                self._ask_next(person)

    def _ask_next(self, person: dict) -> None:
        for row in self._store.open_drafts():
            if row["state"] != "draft" or row["draft"].get("requester", {}).get("id") != person["id"]:
                continue
            key = f"d{row['number']}"
            given = questions.given(self._store, key)
            for index, item in enumerate(board.questions(row)):
                asked = {"draft": self._store.first_version(row["number"]), "text": item["text"], "options": item.get("options") or []}
                old = next((one for one in person["answers"] if _same(one, asked)), None)
                if index not in given and old:  # The task has a new version, and the owner did not use this answer yet.
                    questions.give(self._store, key, index, old["kind"], old["words"], by=person["name"])
                elif given.get(index, {}).get("kind", questions.REQUESTER) == questions.REQUESTER:
                    card = self._send(person, _question(row, item), reply_markup=_keys(asked["options"]))
                    self._keep({**person, "asked": {**asked, "card": card}} if card else {**person, "ask_at": self._clock() + AGAIN_SECONDS})
                    return

    # The reading. The bot does it, because it has the model and the repositories.
    def ready(self) -> list[dict]:
        """Return the people whose messages the bot can read now."""
        return [person for person in self._state()["people"].values()
                if person["read_at"] <= self._clock() and self._store.waiting(person["id"])]

    def was_read(self, person: dict, count: int) -> None:
        self._keep({**person, "error": ""})
        self._send(person, KEPT.format(n=count) if count else NO_REQUEST)

    def not_read(self, person: dict, error: Exception) -> None:
        """Try again later. Tell the owner one time for the same error."""
        if person.get("error") != str(error):
            self._tell(NOT_READ.format(name=person["name"], error=error))
        self._keep({**person, "error": str(error), "read_at": max(self._clock() + AGAIN_SECONDS, getattr(error, "until", 0))})


def _same(one: dict, two: dict) -> bool:
    return (one["draft"], one["text"]) == (two["draft"], two["text"])


def _question(row: dict, item: dict) -> str:
    """Return a question in the tone of the chat, below the words that it is about."""
    empty = item["text"].rstrip(":") in row["draft"].get("missing", [])
    options = [f"{number}. {option}" for number, option in enumerate(item.get("options") or [], 1)]
    lines = [QUESTION.format(about=" ".join(row["quotes"])[:200], question=EMPTY_FIELD.format(name=item["text"].rstrip(":")) if empty else questions.words(item))]
    return "\n".join([*lines, "", *options, "", CHOOSE] if options else [*lines, "", REPLY])


def _keys(options: list[str]) -> dict:
    """Return a button for each option. Without options, Telegram opens a reply to the question by itself."""
    if not options:
        return {"force_reply": True}
    return {"inline_keyboard": [_button(f"{number}. {option}"[:48], f"answer:{number - 1}") for number, option in enumerate(options, 1)]}
