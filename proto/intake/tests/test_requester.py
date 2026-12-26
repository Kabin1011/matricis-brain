"""Tests of the requester, who sends work and answers questions, and decides nothing. No test uses the network, except to this
computer. The texts are invented."""
from __future__ import annotations

import json
import re
import sqlite3
import unittest

import test_intake as base
import test_talk
from test_intake import BUG_FORM, OWNER, PNG, draft, message
from test_talk import TWO

import agents
import cards
import questions
import requester
import telegram
from store import Store

BOSS, STRANGER = 7, 9


def chat(*drafts):
    return {"messages": [message(1, "bỏ cái trang này đi")], "drafts": list(drafts) or [draft("Old page", questions=TWO)]}


class RequesterBase(test_talk.TalkBase):
    def setUp(self):
        super().setUp()
        self.ask.results = []
        self.tap("people:invite:web")
        self.link = re.search(r"start=([\w-]+)", self.texts()[-1])[1]

    def boss(self, text="", sender=BOSS, **more):
        """Let the requester send a message, and do the work of the bot."""
        start = len(self.state["sent"])
        self.push(sender=sender, **({"text": text} if text else {}), **more)
        self.state["updates"][-1]["message"]["from"]["first_name"] = "Minh"
        self.bot.step()
        return start

    def boss_taps(self, data, card, sender=BOSS):
        self.press(data, sender=sender)
        self.state["updates"][-1]["callback_query"]["message"] = {"message_id": card, "chat": {"id": sender, "type": "private"}}
        self.bot.step()

    def join(self):
        self.boss(f"/start {self.link}")

    def wait(self, seconds=requester.QUIET_SECONDS):
        self.now += seconds
        self.bot.step()

    def to(self, person, start=0):
        return [body for name, body in self.state["sent"][start:] if name == "sendMessage" and body["chat_id"] == person]

    def card(self):
        """Return the number of the message with the last question for the requester."""
        return json.loads(self.store.get("requesters"))["people"][str(BOSS)]["asked"]["card"]

    def request(self, *drafts):
        self.join()
        self.ask.results.append(chat(*drafts))
        self.boss("bỏ cái trang này đi")
        self.wait()


class InviteTests(RequesterBase):
    def test_link_works_one_time_and_the_owner_hears_of_it(self):
        self.assertLessEqual(len(self.link), 64, "the limit of Telegram")
        self.join()
        self.assertIn("Minh", self.to(OWNER)[-1]["text"])
        self.assertIn(f"people:remove:{BOSS}", json.dumps(self.to(OWNER)[-1]["reply_markup"]))
        self.assertEqual(len(self.to(BOSS)), 1)
        self.boss(f"/start {self.link}", sender=STRANGER)
        self.assertEqual(self.to(STRANGER), [])

    def test_wrong_old_or_public_use_of_the_link_gives_no_access(self):
        self.boss("/start wrong")
        self.boss("/start")
        self.boss(f"/start {self.link}", chat={"id": -5, "type": "group"})
        self.now += requester.INVITE_SECONDS + 1
        self.join()
        self.boss("bỏ cái trang này đi")
        self.assertEqual((self.to(BOSS), self.to(-5), self.store.waiting(BOSS)), ([], [], []))

    def test_removed_person_is_a_stranger_again(self):
        self.join()
        self.boss("bỏ cái trang này đi")
        self.tap(f"people:remove:{BOSS}")
        start = self.boss("còn ai không")
        self.wait()
        self.assertEqual((self.to(BOSS, start), self.store.waiting(BOSS), self.ask.calls), ([], [], []))
        self.tap("people:list")
        self.assertIn(requester.NOBODY, self.texts()[-1])

    def test_help_leads_to_the_list(self):
        self.send("/help")
        self.assertIn("people:list", self.keys())
        self.tap("people:list")
        self.assertEqual(self.keys(), ["people:invite:web", "people:invite:server"])


class RequestTests(RequesterBase):
    def test_messages_become_one_draft_for_the_owner(self):
        self.join()
        self.ask.results.append(chat())
        start = self.boss("bỏ cái trang này đi")
        self.boss(photo=[{"file_id": "large"}], caption="trang này nè. Ghi là quan trọng")
        self.assertEqual((self.ask.calls, self.store.waiting_count(), len(self.to(BOSS, start))), ([], 0, 1))
        self.assertEqual(self.to(OWNER, start), [], "the inbox of the owner does not change")
        self.wait()
        given = self.ask.calls[0]
        self.assertEqual(given["pictures"], [PNG])
        self.assertIn("No part of it is from the owner", given["text"])
        self.assertIn("Ghi là quan trọng", given["text"].split("No part of it is from the owner")[1])
        self.assertNotIn("The owner wrote these notes", given["text"])
        row = self.store.draft(1)
        self.assertEqual((row["state"], row["draft"]["repo"], row["draft"]["requester"]), ("draft", "web", {"id": BOSS, "name": "Minh"}))
        self.assertIn("từ Minh", self.to(OWNER, start)[0]["text"])

    def test_form_needs_no_model(self):
        self.join()
        self.boss(BUG_FORM)
        self.wait()
        self.assertEqual(self.ask.calls, [])
        self.assertEqual(self.store.draft(1)["draft"]["requester"]["id"], BOSS)

    def test_a_repeat_joins_only_when_the_owner_says_so(self):
        self.task(draft("Old page", questions=[]))
        self.join()
        self.ask.results.append(chat(draft("Old page again", questions=[])))
        self.ask.same = [{"key": "N1", "same_as": "T-0001", "certain": True, "reason": "Cùng trang.", "adds": []}]
        self.boss("bỏ cái trang này đi")
        self.wait()
        self.assertEqual((self.store.draft(2)["state"], self.store.repeats(1)), ("draft", []))
        self.assertIn("join:2", self.keys())

    def test_error_keeps_the_messages_and_tells_the_owner_one_time(self):
        self.join()
        self.ask.results += [agents.NoQuota("intake", self.now + 5000), agents.NoQuota("intake", self.now + 9000), chat()]
        self.boss("bỏ cái trang này đi")
        self.wait()
        self.wait(1)
        self.assertEqual((len(self.ask.calls), len(self.store.waiting(BOSS))), (1, 1))
        self.wait(5000)
        self.wait(5000)
        self.assertEqual((len(self.ask.calls), self.store.draft(1)["state"]), (3, "draft"))
        self.assertEqual(sum("tự thử lại" in text for text in self.texts()), 1)

    def test_store_of_an_older_version(self):
        folder = self.root / "old"
        folder.mkdir()
        old = sqlite3.connect(folder / "intake.db")
        old.executescript("CREATE TABLE item(id INTEGER PRIMARY KEY, update_id INTEGER UNIQUE, text TEXT NOT NULL, picture BLOB, "
                          "received REAL NOT NULL, batch INTEGER); INSERT INTO item(text, received) VALUES('cũ', 1);")
        old.close()
        for _ in range(2):
            store = Store(folder)
            self.addCleanup(store.close)
            self.assertEqual(([row["text"] for row in store.waiting()], store.waiting(BOSS)), (["cũ"], []))


class AnswerTests(RequesterBase):
    def test_answer_waits_for_the_owner(self):
        self.request()
        first = self.to(BOSS)[-1]
        self.assertIn("Ý anh là bỏ hẳn hay thay?", first["text"])
        self.assertIn("bỏ cái trang này đi", first["text"])
        self.boss_taps("answer:1", self.card())
        self.assertIn("Thay bằng trang mới", self.to(OWNER)[-1]["text"])
        self.assertEqual(self.store.draft(1)["state"], "draft")
        self.assertEqual(questions.given(self.store, "d1"), {0: {"kind": "option", "text": "Thay bằng trang mới", "by": "Minh"}})
        self.boss("chỉ admin thôi", reply_to_message={"message_id": self.card()})
        self.assertIsNone(self.store.draft(2), "no new version before the owner sends the answers")
        self.assertEqual(self.store.waiting(BOSS), [])
        self.tap("q:d1:2")
        shown = self.last()
        self.assertIn("Minh: chỉ admin thôi", shown["text"])
        self.tap(shown["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        new = self.store.draft(2)["draft"]
        self.assertEqual((new["questions"], new["requester"]["id"], len(new["notes"])), ([], BOSS, 2))

    def test_owner_does_not_send_an_answer_that_came_after_the_list(self):
        self.request()
        self.tap("qpick:d1:1:0")
        self.tap("q:d1:2")
        button = self.last()["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.boss_taps("answer:0", self.card())
        self.tap(button)
        self.assertIsNone(self.store.draft(2))
        self.assertIn("Minh: Bỏ hẳn", self.texts()[-1])

    def test_answer_of_the_owner_wins(self):
        self.request()
        card = self.card()
        self.tap("qpick:d1:0:0")
        self.boss_taps("answer:1", card)
        self.assertEqual(questions.given(self.store, "d1")[0], {"kind": "option", "text": "Bỏ hẳn"})
        self.assertIn(requester.NOT_OPEN, [body["text"] for body in self.to(BOSS)])

    def test_new_text_is_a_request_and_a_button_makes_it_an_answer(self):
        self.request()
        self.boss("bỏ hẳn nhé")
        self.assertEqual(len(self.store.waiting(BOSS)), 1)
        self.boss_taps("answer:inbox", len(self.state["sent"]))
        self.assertEqual((self.store.waiting(BOSS), questions.given(self.store, "d1")[0]["text"]), ([], "bỏ hẳn nhé"))
        self.wait()
        self.assertEqual(len(self.ask.calls), 1)

    def test_answer_stays_when_the_owner_sends_only_an_other_one(self):
        self.request()
        self.boss_taps("answer:0", self.card())
        self.bot.order(json.dumps({"id": "a", "do": "correct", "number": 1, "task": "T-0001", "answers": {"1": "Chỉ admin"}}))
        self.bot.step()
        self.assertEqual(questions.given(self.store, "d2"), {0: {"kind": "option", "text": "Bỏ hẳn", "by": "Minh"}})

    def test_owner_can_ask_again(self):
        self.request()
        self.boss_taps("answer:0", self.card())
        self.boss_taps("answer:0", self.card())
        self.tap("qpick:d1:0:requester")
        self.assertIn("Ý anh là bỏ hẳn hay thay?", self.to(BOSS)[-1]["text"])

    def test_empty_field_of_a_form(self):
        self.join()
        self.boss(BUG_FORM.replace("Giờ cũ", ""))
        self.wait()
        self.assertEqual(self.to(BOSS)[-1]["reply_markup"], {"force_reply": True})
        self.assertIn("Mẫu còn thiếu mục: Kết quả nhìn thấy", self.to(BOSS)[-1]["text"])

    def test_blocked_bot_does_not_stop_the_work(self):
        self.join()
        self.ask.results.append(chat())
        self.boss("bỏ cái trang này đi")
        self.state["fail"] = {"sendMessage": 403}
        self.wait()
        self.state["fail"] = {}
        self.wait(5)
        self.assertEqual(self.store.draft(1)["state"], "draft")
        start = len(self.state["sent"])
        self.wait(requester.AGAIN_SECONDS)
        self.assertEqual(len(self.to(BOSS, start)), 1)


class AuthorityTests(RequesterBase):
    def test_no_button_and_no_text_of_a_requester_reaches_an_order_of_the_owner(self):
        """Give each action of the bot and of the desk, also with the card of the owner, from the account of the requester."""
        self.request()
        self.task(draft("Secret plan", questions=TWO))
        before, start = self.store.drafts(), len(self.state["sent"])
        actions = (telegram.SLOW + telegram.DRAFT_ORDERS + telegram.NEXT_WORK + telegram.ERRAND_ORDERS + tuple(self.bot.desk.BUTTONS)
                   + ("inbox", "go", "choose", "web", "notion", "clear", "qsend", "qsendall", "talkweb", "talkfix", "people", "hide", "show", "ask", "repo", "forms"))
        for action in dict.fromkeys(actions):
            for value in ("1", "2", "d1", "d2:0", "invite:web", f"remove:{BOSS}", "list"):
                self.press(f"{action}:{value}", sender=BOSS)
                self.state["updates"][-1]["callback_query"]["message"] = {"message_id": 3, "chat": {"id": BOSS, "type": "private"}}
        self.bot.step()
        for text in ("/tasks", "Tasks", "/help", "duyệt T-0001", "T-0002 là gì?", "nhớ: ghi vào trang này"):
            self.push(sender=BOSS, text=text, reply_to_message={"message_id": self.store.draft(1)["card"]})
        self.bot.step()
        self.assertEqual(self.store.drafts(), before)
        self.assertEqual((self.to(OWNER, start), self.store.talks(), self.store.waiting_count()), ([], [], 0))
        self.assertEqual(json.loads(self.store.get("requesters"))["people"][str(BOSS)]["name"], "Minh")
        said = json.dumps(self.to(BOSS), ensure_ascii=False)
        for secret in ("Secret plan", "T-000", cards.HELP[:30], "open:", "done:"):
            self.assertNotIn(secret, said)

    def test_the_module_gets_no_part_of_the_bot(self):
        """A requester cannot start work, because the module has no access to the bot, to the sessions and to the hand-over."""
        found = {name for name, value in vars(requester).items() if type(value).__name__ == "module"}
        self.assertEqual(found, {"json", "secrets", "time", "board", "cards", "questions"})
        self.assertFalse([value for value in vars(self.bot.requesters).values() if isinstance(value, telegram.Bot)])

    def test_strangers_still_get_nothing(self):
        self.request()
        start = self.boss("xoá hết đi", sender=STRANGER)
        self.boss_taps("answer:0", self.card(), sender=STRANGER)
        self.assertEqual((self.to(STRANGER, start), questions.given(self.store, "d1")), ([], {}))


if __name__ == "__main__":
    unittest.main()
