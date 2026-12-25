"""Tests of the list of tasks, of the open questions on the phone, and of the questions to Claude. No test uses the network,
except to this computer. The texts are invented."""
from __future__ import annotations

import json
import queue
import re
import time
import unittest
from unittest import mock

import test_errands as errand_base
import test_intake as base
from test_intake import BUG_FORM, draft, extraction, git, grounding, plan, research

import agents
import board
import cards
import gather
import pipeline
import questions
import repo
import rpi
import talk
import telegram
from desk import Desk, command


def question(text="Bỏ trang này hay thay bằng trang khác?", *options, blocking=True):
    return {"text": text, "why": "Hai cách cần sửa khác nhau.", "options": list(options), "send": "Ý anh là bỏ hẳn hay thay?", "blocking": blocking}


TWO = [question("Bỏ trang cũ hay thay?", "Bỏ hẳn", "Thay bằng trang mới"), question("Ai được xem?", "Tất cả", "Chỉ admin", blocking=False)]


def reply(answer="", **more):
    return {"kind": "question", "look": "none", "repo": "", "question": "Q?", "answer": answer, "tasks": [], **more}


class FakeTalk:
    """The agents of the thread that answers."""

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def __call__(self, system, text, pictures, schema, *, step, folder=None, **_):
        self.calls.append({"step": step, "system": system, "input": json.loads(text), "folder": folder, "pictures": pictures})
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result, {"cost_usd": 0.01, "seconds": 1}


class TalkBase(errand_base.ErrandBase):
    def setUp(self):
        super().setUp()
        self.talk = FakeTalk()
        self.talker = talk.Talker(None, lambda: self.bot.configs, help_text=cards.HELP, say=self.log.append, pause=0,
                                  new_message=lambda: self.log.append("new message"))

    def answer(self, *results):
        """Do the work of the thread that answers, until it has nothing to do."""
        self.talk.results += results
        desk = Desk(self.bot.api, self.store, base.OWNER, lambda: self.now)
        while self.talker.work(desk, self.talk):
            pass

    def task(self, *drafts, repo="web"):
        """Keep tasks as the intake step makes them."""
        made = [dict(item, repo=repo, where=[], findings=[]) for item in drafts or [draft(questions=TWO)]]
        return self.store.add_batch([], git_head(self.path), [], [], [], [(item, ["bỏ cái trang này đi"]) for item in made])

    def last(self, method="sendMessage"):
        return next(body for name, body in reversed(self.state["sent"]) if name == method)

    def tap(self, data, card=0):
        self.press(data)
        if card:
            self.state["updates"][-1]["callback_query"]["message"] = {"message_id": card}
        self.bot.step()


def git_head(path):
    return repo.git(path, "rev-parse", "HEAD")


class CommandTests(unittest.TestCase):
    def test_name_of_the_bot_and_a_path(self):
        self.assertEqual(command("/TASKS@my_bot  now"), "/tasks")
        self.assertEqual(command("/help\nplease"), "/help")
        for text in ("không phải lệnh", "/api/users trả về lỗi 500", "/ lỗi", "/trang-chủ bị trắng"):
            self.assertEqual(command(text), "", text)

    def test_only_two_commands_and_each_text_names_no_other_command(self):
        """The owner wants the smallest list of commands (D-038)."""
        self.assertEqual([name for name, _ in cards.COMMANDS], ["tasks", "help"])
        self.assertTrue("".join(name + text for name, text in cards.COMMANDS).isascii())
        texts = [value for value in vars(cards).values() if isinstance(value, str)]
        self.assertEqual(set(re.findall(r"(?<![\w/<.])/[a-z]+(?![\w/])", "\n".join(texts))), {"/tasks", "/help"})

    def test_what_looks_like_a_question(self):
        for text in ("task nào đang chờ tôi?", "có task nào xong chưa", "vì sao T-0002 bị dừng", "what is next", "liệt kê các pr đang mở"):
            self.assertTrue(talk.is_question(text), text)
        for text in ("Đồng hồ bị trễ", "Sửa nút Lưu giúp anh", "", "x" * 500 + "?", "[BÁO LỖI]\nTóm tắt: a\nb\nc\nd?"):
            self.assertFalse(talk.is_question(text), text)
        for text in ("task", "Các task", "xem các active task", "tasks?", "việc đang làm", "list all tasks"):
            self.assertTrue(talk.wants_list(text), text)
        self.assertFalse(talk.wants_list("các task này sai rồi"))

    def test_ids_in_a_text(self):
        self.assertEqual(talk.named("so t2 với T-0010 và N-3, xem lại T-0002"), ["T-0002", "T-0010", "N-0003"])


class ListTests(TalkBase):
    def test_list_has_one_button_with_the_next_action_for_each_task(self):
        self.task(draft("Old page", questions=TWO), draft("Slow clock", questions=[]))
        for text in ("/tasks", "Tasks", "xem các active task"):
            self.send(text)
            self.assertIn("Cần bạn:\n• T-0001, 2 câu hỏi chờ bạn: Old page\n• T-0002, chờ bạn duyệt task: Slow clock", self.texts()[-1])
        rows = self.last()["reply_markup"]["inline_keyboard"]
        self.assertEqual([[key["text"] for key in row] for row in rows], [["Answer: T-0001 Old page"], ["Decide: T-0002 Slow clock"]])
        self.assertEqual((self.keys(), self.store.waiting_count(), self.ask.calls), (["card:d1", "card:d2"], 0, []))
        self.tap("card:d1")
        self.assertEqual(self.keys()[:2], ["q:d1:0", "plan:1"])

    def test_long_list_has_pages_in_one_message(self):
        self.task(*[draft(f"Task {number}", questions=[]) for number in range(1, 12)])
        self.send("/tasks")
        self.assertEqual((len(self.keys()), self.keys()[-1]), (9, "list:1"))
        self.tap("list:1", 5)
        page = self.last("editMessageText")
        self.assertEqual(page["message_id"], 5)
        self.assertIn("T-0011", page["text"])
        self.assertNotIn("T-0008", page["text"])
        self.assertEqual(page["reply_markup"]["inline_keyboard"][-1], [{"text": "Previous", "callback_data": "list:0"}])

    def test_finished_tasks_come_last_and_need_nothing(self):
        self.task(draft("Old page", questions=[]), draft("New", questions=[]))
        self.store.decide(1, "approved")
        number = self.store.add_plan(1, {"plan": plan(), "pull_request": "https://github.com/a/b/pull/1"})
        for old, new in (("waiting", "running"), ("running", "built"), ("built", "pushed")):
            self.store.move_plan(number, old, new)
        self.assertEqual([(item["id"], item["next"]) for item in board.open_work(self.store)], [("T-0002", "approve_task")])
        self.assertEqual([(item["id"], item["next"]) for item in board.closed_work(self.store)], [("T-0001", "done")])
        self.assertEqual(board.closed_work(self.store, time.time() + 8 * 86400), [])
        self.send("/tasks")
        self.assertIn("Xong gần đây:\n• T-0001", self.texts()[-1])


class QuestionTests(TalkBase):
    def test_owner_answers_with_buttons_and_then_the_plan_starts(self):
        self.task()
        self.tap("card:d1")
        self.assertIn("Câu hỏi còn mở", self.texts()[-1])
        self.tap("q:d1:0")
        first = self.last()
        card = len(self.state["sent"])
        self.assertIn("Câu 1/2 · chặn việc", first["text"])
        self.assertIn("Vì sao cần: Hai cách", first["text"])
        self.assertEqual(self.keys(), ["qpick:d1:0:0", "qpick:d1:0:1", "qtype:d1:0", "qpick:d1:0:decide", "qpick:d1:0:requester", "q:d1:1"])
        self.assertTrue(all(len(key.encode()) <= 64 for key in self.keys()))
        self.tap("qpick:d1:0:1", card)
        self.assertIn("Câu 2/2", self.last("editMessageText")["text"])
        self.tap("qpick:d1:1:decide", card)
        end = self.last("editMessageText")
        self.assertIn("<b>Thay bằng trang mới</b>", end["text"])
        self.assertEqual([key["callback_data"] for row in end["reply_markup"]["inline_keyboard"] for key in row], ["qplan:d1", "qsend:d1", "q:d1:1", "qreview:0"])
        self.assertEqual(self.ask.calls, [], "no model for the questions")

        self.step("qplan:d1", grounding(0), research(), plan())
        note = self.ask.calls[0]["text"]
        self.assertIn("Question: Bỏ trang cũ hay thay?\nAnswer: Thay bằng trang mới", note)
        self.assertIn("Question: Ai được xem?\nAnswer: You decide.", note)
        new = self.store.draft(2)
        self.assertEqual((self.store.draft(1)["state"], new["state"], questions.given(self.store, "d1")), ("replaced", "approved", {}))
        self.assertIn("Thay bằng trang mới", new["draft"]["notes"][0])
        self.assertIn("Thay bằng trang mới", self.ask.calls[1]["text"], "the research gets the exact words")
        self.assertEqual(self.store.plan(1)["state"], "waiting")

    def test_typed_answer_and_a_question_for_the_requester(self):
        self.task()
        self.tap("q:d1:0")
        card = len(self.state["sent"])
        self.send("chỉ ẩn nó đi", reply_to_message={"message_id": card})
        self.assertEqual(questions.given(self.store, "d1")[0], {"kind": "own", "text": "chỉ ẩn nó đi"})
        self.assertIn("Câu 2/2", self.texts()[-1], "the next question comes below the text of the owner")
        self.tap("qtype:d1:1")
        self.send("nhóm sale được xem không?")
        self.assertEqual(questions.given(self.store, "d1")[1]["text"], "nhóm sale được xem không?")
        self.tap("qpick:d1:1:requester")
        self.tap("qcopy:d1")
        self.assertIn("<code>Ý anh là bỏ hẳn hay thay?</code>", self.texts()[-1])
        note = questions.note(self.store.draft(1), questions.given(self.store, "d1"))
        self.assertIn("chỉ ẩn nó đi", note)
        self.assertNotIn("Ai được xem?", note, "this question stays open")
        self.assertEqual((self.store.waiting_count(), self.store.talks()), (0, []))

    def test_no_plan_when_a_question_still_stops_the_work(self):
        self.task()
        questions.give(self.store, "d1", 1, questions.DECIDE)
        still = grounding(0)
        still["drafts"][0]["questions"] = [TWO[0]]
        self.step("qplan:d1", still)
        self.assertIn("T-0001: đã cập nhật, nhưng còn câu hỏi chặn việc", self.texts()[-1])
        self.assertIsNone(self.store.plan(1))

    def test_answers_stay_after_an_error_and_old_buttons_do_nothing(self):
        self.task()
        questions.give(self.store, "d1", 0, questions.OPTION, "Bỏ hẳn")
        self.step("qsend:d1", base.claude_cli.ClaudeError("no network"))
        self.assertIn("no network", self.texts()[-1])
        self.assertEqual(questions.given(self.store, "d1")[0]["text"], "Bỏ hẳn")
        self.tap("reject:1")
        for data in ("q:d1:0", "qpick:d1:0:0", "qsend:d1", "qplan:d1", "qcopy:d1", "q:d99:0"):
            self.tap(data)
        self.assertEqual(self.texts()[-1], cards.CLOSED)
        self.assertEqual(self.store.draft(1)["state"], "rejected")

    def test_answers_to_a_plan_make_a_new_plan(self):
        self.task(draft(questions=[]))
        first = dict(plan(), questions=[question("Múi giờ nào?", "Sydney", "Hà Nội")])
        self.step("plan:1", research(), first)
        self.assertEqual(self.keys()[:2], ["q:p1:0", "drop:1"])
        self.tap("qpick:p1:0:0")
        self.assertIn("qsend:p1", self.keys())
        self.assertNotIn("qplan:p1", self.keys())
        self.step("qsend:p1", plan())
        self.assertIn("Answer: Sydney", self.store.plan(2)["task"]["notes"][0])
        self.assertEqual(self.store.plan(1)["state"], "replaced")

    def test_empty_field_of_a_form(self):
        self.send(BUG_FORM.replace("Tóm tắt: Đồng hồ bị trễ\n", ""))
        self.step("inbox:web")
        number = self.store.open_drafts()[0]["number"]
        self.tap(f"q:d{number}:0")
        self.assertIn("Sếp chưa điền cột: Tóm tắt", self.texts()[-1])
        self.assertNotIn(f"qpick:d{number}:0:decide", self.keys(), "the bot does not invent a field of a form")
        self.send("Đồng hồ chậm 1 giờ", reply_to_message={"message_id": len(self.state["sent"])})
        self.tap(f"qsend:d{number}")
        self.assertEqual(self.store.open_drafts()[-1]["draft"]["title"], "Đồng hồ chậm 1 giờ")

    def test_old_questions_get_simple_words_one_time(self):
        self.task(draft(questions=[{"text": "Ý m là sao?", "blocking": True}]))
        self.answer({"questions": [question("Bỏ trang cũ?", "Bỏ", "Giữ", blocking=False)]})
        new = self.store.draft(1)["draft"]["questions"]
        self.assertEqual((new[0]["text"], new[0]["blocking"], new[0]["send"]), ("Bỏ trang cũ?", True, "Ý m là sao?"))
        self.assertEqual(pipeline.questions(self.store, 1), ["Ý m là sao?"], "the text for the requester does not change")
        self.assertEqual(questions.old(self.store), [])

    def test_a_result_with_a_different_number_of_questions_changes_nothing(self):
        self.task(draft(questions=[{"text": "Ý m là sao?", "blocking": True}]))
        self.answer({"questions": []})
        self.assertEqual(self.store.draft(1)["draft"]["questions"], [{"text": "Ý m là sao?", "blocking": True}])
        self.assertEqual(len(self.talk.calls), 1, "the thread does not try again and again")


def said(number, quote, text="", option=0, you_decide=False):
    return {"number": number, "option": option, "you_decide": you_decide, "text": text, "quote": quote}


class ListTests(TalkBase):
    """All open questions in one list, and one reply for them."""

    def setUp(self):
        super().setUp()
        self.task(draft(questions=TWO), draft(questions=[question("Lỗi có ở máy nào?", "Production", "Máy local")]))

    def match(self, *answers, not_used=""):
        self.answer({"answers": list(answers), "not_used": not_used})

    def given(self):
        return {item["n"]: item["given"] and item["given"]["text"] for item in gather.with_answers(self.store)}

    def button(self, name):
        return next(key["callback_data"] for line in self.last()["reply_markup"]["inline_keyboard"] for key in line if key["text"].startswith(name))

    def test_list_has_all_questions_of_all_tasks_and_uses_no_model(self):
        self.tap("qlist:0")
        text, end = self.texts()[-2:]
        for part in ("3 câu hỏi đang mở ở 2 task", "1. Bỏ trang cũ hay thay?\n    a) Bỏ hẳn\n    b) Thay", "2. Ai được xem?", "T-0002", "3. Lỗi có ở máy nào?"):
            self.assertIn(part, text)
        self.assertNotIn("Hai cách cần sửa khác nhau", text)
        self.assertEqual((end, self.keys(), self.talk.calls), (cards.LIST_END, ["qall:0"], []))
        self.send("/tasks")
        self.assertEqual(self.keys()[0], "qlist:0")

    def test_long_list_is_complete_in_more_than_one_message(self):
        self.task(*[draft(questions=[question(f"Câu {number}: " + "x" * 300, "y" * 80, "z" * 80)]) for number in range(20)])
        pages = cards.question_list(gather.with_answers(self.store))
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(page) <= cards.LIMIT for page in pages))
        self.assertEqual(sum(page.count("x" * 300) for page in pages), 20)

    def test_owner_asks_for_the_list_in_own_words(self):
        for text in ("gom hết câu hỏi của các task lại cho tôi", "Ask Claude, gather all the questions that I need to ask the manager"):
            self.assertTrue(talk.is_question(text), text)
        self.send("gom hết câu hỏi của các task lại cho tôi")
        self.answer(reply(look="questions"))
        self.assertIn("3 câu hỏi đang mở ở 2 task", self.texts()[-2])

    def test_one_reply_answers_the_questions_of_two_tasks_after_a_check(self):
        self.tap("qlist:0")
        self.tap("qall:0")
        self.send("Trang cũ thì bỏ hẳn nhé, lỗi thì chỉ bản production, mà nhớ báo khách trước")
        self.match(said(1, "trang cũ thì bỏ hẳn nhé", option=1), said(3, "lỗi thì chỉ bản production", "Chỉ bản production"),
                   said(2, "ai cũng xem được", "Tất cả"), said(9, "bỏ hẳn", "x"), not_used="nhớ báo khách trước")
        text = self.texts()[-1]
        self.assertEqual(self.given(), {1: "Bỏ hẳn", 2: None, 3: "Chỉ bản production"}, "words that are not in the message are no answer")
        for part in ("Xem lại 2 câu trả lời", "Chưa trả lời: câu 2.", "Phần chưa dùng đến: nhớ báo khách trước\nai cũng xem được"):
            self.assertIn(part, text)
        self.assertEqual((self.store.draft(1)["state"], self.ask.calls), ("draft", []), "nothing changes before the owner sends")

        send = self.button("Send to 2 tasks only")
        self.ask.results += [{"drafts": [grounding(0)["drafts"][0]]}, {"drafts": [grounding(0)["drafts"][0]]}]
        self.tap(send)
        self.assertEqual([self.store.draft(number)["state"] for number in (1, 2)], ["replaced", "replaced"])
        self.assertIn("Answer: Bỏ hẳn", self.ask.calls[0]["text"])
        self.assertIn("Answer: Chỉ bản production", self.ask.calls[1]["text"])
        self.tap(send)
        self.assertIn(cards.CHANGED, self.texts()[-2:])
        self.assertEqual(len(self.ask.calls), 2, "a second press sends nothing")

    def test_short_reply_needs_no_model(self):
        self.tap("qlist:0")
        self.send("1b, 3 a")
        self.assertEqual((self.given(), self.talk.calls), ({1: "Thay bằng trang mới", 2: None, 3: "Production"}, []))
        for text in ("1a 9b", "1z", "1a bỏ", "1 bỏ hẳn", ""):
            self.assertEqual(gather.quick(text, gather.with_answers(self.store)), [], text)

    def test_changed_answers_need_a_new_check(self):
        self.tap("qlist:0")
        self.send("1a")
        old = self.button("Send to 1 task, then")
        self.send("1b")
        self.tap(old)
        self.assertEqual(self.texts()[-2], cards.CHANGED)
        self.assertEqual(self.store.draft(1)["state"], "draft")

    def test_forwarded_reply_with_more_than_one_message(self):
        self.tap("qall:0")
        for text in ("bỏ đi em", "cái lỗi kia ở production"):
            self.send(text, forward_origin={"type": "user"})
        self.match(said(1, "bỏ đi em", option=1), said(3, "cái lỗi kia ở production", option=1))
        self.assertEqual(self.talk.calls[0]["input"]["message"], "bỏ đi em\ncái lỗi kia ở production")
        self.assertEqual((len(self.talk.calls), self.given()), (1, {1: "Bỏ hẳn", 2: None, 3: "Production"}))
        self.send("Đồng hồ bị trễ")
        self.assertEqual(self.store.waiting_count(), 1, "a different text after the reply is work")

    def test_reply_from_the_inbox_and_the_unused_part(self):
        self.store.set("repos", '["web", "server"]')
        self.store.add_item("bỏ hẳn trang cũ. À thêm nút in nữa", None)
        self.bot.desk.offer()
        self.assertIn("talk:answers", self.keys())
        self.tap("talk:answers")
        self.match(said(1, "bỏ hẳn trang cũ", option=1), not_used="thêm nút in nữa")
        self.tap(self.button("Make a task from the unused part"))
        self.assertEqual([item["text"] for item in self.store.waiting()], ["thêm nút in nữa"])

    def test_a_question_keeps_its_number(self):
        """The owner can copy the list, and the reply can come after a task changed."""
        self.assertEqual(sorted(self.given()), [1, 2, 3])
        self.store.decide(1, "rejected")
        self.assertEqual(sorted(self.given()), [3])
        self.task(draft(questions=[question("Mới?"), TWO[0]]))
        self.assertEqual({item["n"]: item["question"]["text"] for item in gather.listed(self.store)},
                         {3: "Lỗi có ở máy nào?", 4: "Mới?", 5: "Bỏ trang cũ hay thay?"})

    def test_task_that_changed_during_the_call_keeps_its_questions(self):
        self.tap("qlist:0")
        self.tap("qall:0")
        self.send("trang cũ bỏ hẳn, còn lại chưa biết")

        def change(*_, **__):
            self.store.decide(1, "rejected")
            return {"answers": [said(1, "trang cũ bỏ hẳn", option=1)], "not_used": ""}, {}
        self.talker.work(Desk(self.bot.api, self.store, base.OWNER, lambda: self.now), change)
        self.assertEqual(questions.given(self.store, "d1"), {})
        self.assertIn("không thấy câu trả lời rõ ràng", self.texts()[-1])

    def test_app_sends_the_answers_by_number(self):
        self.assertTrue(talk.from_app(self.store, json.dumps({"id": "m", "do": "match", "note": "production"})))
        self.match(said(3, "production", option=1))
        self.bot._idle()
        self.assertEqual([item["n"] for item in json.loads(self.store.get("listed"))], [1, 2, 3])
        self.ask.results += [{"drafts": [grounding(0)["drafts"][0]]}, {"drafts": [grounding(0)["drafts"][0]]}]
        asked = {item["n"]: item["text"] for item in json.loads(self.store.get("listed"))}
        self.bot.order(json.dumps({"id": "s", "do": "answer_all", "note": "", "answers": {"1": "Bỏ hẳn", "2": "", "3": "Production"}, "asked": asked}))
        self.assertIn("Answer: You decide", self.ask.calls[0]["text"])
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], "done")
        self.assertEqual(self.store.get("answers"), "{}")
        self.bot.order(json.dumps({"id": "t", "do": "answer_all", "answers": {"7": "x"}}))
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], "closed")

    def test_task_keeps_its_id_after_an_answer(self):
        self.bot._idle()
        self.ask.results.append({"drafts": [grounding(0)["drafts"][0]]})
        self.bot.order(json.dumps({"id": "s", "do": "correct", "number": 1, "task": "T-0001", "note": "Bỏ hẳn"}))
        row = self.store.open_drafts()[-1]
        self.assertEqual((row["number"], row["id"], row["state"]), (3, "T-0001", "draft"))
        self.assertEqual(sorted(item["id"] for item in board.open_work(self.store)), ["T-0001", "T-0002"])
        self.assertEqual(talk.named("t3 với T-0001, N-3", self.store), ["T-0001", "N-0003"], "an old card has the number of a version")
        self.store.set("held", json.dumps([{"id": "plan:3", "task": "T-0003", "until": 0, "step": "plan", "told": True, "note": ""}]))
        self.bot.recover()
        self.assertEqual(self.bot._held()[0]["task"], "T-0001", "work from before D-040 has the old id")
        # A button of the first version does not change the new version.
        self.bot.order(json.dumps({"id": "t", "do": "reject", "number": 1, "task": "T-0001"}))
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], "closed")
        self.assertEqual(self.store.draft(3)["state"], "draft")
        self.store.decide(3, "rejected")
        self.assertEqual(talk._closed(self.store, "T-0001")["state"], "rejected")
        # The new version is row 3. The next new task is row 4, but its number follows the last task.
        [number] = self.store.add_batch([], "c", [], [], [], [(self.store.draft(2)["draft"], [])])
        self.assertEqual((number, self.store.draft(number)["id"]), (4, "T-0003"))
        self.assertEqual(talk.named("T-0003", self.store), ["T-0003"], "a task goes before an old version with this number")
        self.assertEqual(talk._closed(self.store, "T-0003")["state"], "draft")
        self.assertEqual([talk._closed(self.store, name) for name in ("T-0000", "T-0004", "R-0001")], [None] * 3)

    def test_answer_does_not_go_to_a_new_question_with_the_same_number(self):
        """The owner sends the answers two times. The first order closes all questions, so number 1 is free again."""
        self.bot._idle()
        line = json.dumps({"id": "s", "do": "answer_all", "answers": {"1": "Bỏ hẳn"}, "asked": {"1": "Bỏ trang cũ hay thay?"}})
        self.store.decide(1, "rejected")
        self.store.decide(2, "rejected")
        self.bot._idle()
        self.task(draft(questions=[question("Mới?")]))
        self.assertEqual([item["n"] for item in gather.listed(self.store)], [1])
        self.bot.order(line)
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], "questions_changed")
        self.assertEqual((self.ask.calls, self.store.get("answers")), ([], ""))

    def test_sent_answers_have_a_mark_until_the_order_ends(self):
        """The app must not offer the same questions again during the work on their answers."""
        self.bot._idle()
        asked = {item["n"]: item["text"] for item in json.loads(self.store.get("listed"))}
        line = json.dumps({"id": "s", "do": "answer_all", "answers": {"1": "Bỏ hẳn", "2": ""}, "asked": asked})
        gather.order_sent(self.store, line)
        places = [(item["key"], item["index"]) for item in questions.sent(self.store)]
        self.assertEqual(places, [("d1", 0), ("d1", 1)])
        self.ask.results.append({"drafts": [grounding(0)["drafts"][0]]})
        self.bot.order(line)
        self.assertEqual(questions.sent(self.store), [])
        self.assertNotIn("d1", [item["key"] for item in json.loads(self.store.get("listed"))])
        for other in ("x", '{"id": "s", "do": "build", "number": 1}', '{"id": "s", "do": "answer_all", "answers": {"x": "y"}}'):
            gather.order_sent(self.store, other)
        self.assertEqual(questions.sent(self.store), [])
        gather.order_sent(self.store, '{"id": "u", "do": "answer", "number": 4, "answers": {"1": "y"}}')
        self.assertEqual(questions.sent(self.store), [{"order": "u", "key": "p4", "index": 1}])
        questions.end_sent(self.store)
        self.assertEqual(questions.sent(self.store), [])


class AnswerTests(TalkBase):
    def test_typed_question_gets_an_answer_and_makes_no_task(self):
        self.task()
        self.send("task nào nên làm trước?", message_id=77)
        self.assertEqual((self.store.waiting_count(), self.ask.calls), (0, []))
        self.answer(reply("Làm T-0001 trước.", tasks=["T-0001", "T-0999"]))
        body = self.last()
        self.assertEqual((body["text"], body["reply_parameters"]["message_id"]), ("Làm T-0001 trước.", 77))
        self.assertEqual(self.keys(), ["card:d1", "talktask:1"], "a task that does not exist has no button")
        state = self.talk.calls[0]["input"]["state"]
        self.assertEqual(state["open"][0]["state"], talk.NEXT["answer"])
        self.assertEqual(state["open"][0]["buttons"], [
            "Answer 2 questions", "Research and plan", "Save task only", "Reject", "Questions for requester", "Change repository"])
        self.assertEqual(state["open"][0]["details"]["open_questions"], [item["text"] for item in TWO])
        self.assertIsNone(self.talk.calls[0]["folder"])

    def test_next_question_continues_the_talk(self):
        self.send("có gì mới?")
        self.answer(reply("Không có gì."))
        card = len(self.state["sent"])
        self.send("thế hôm qua", reply_to_message={"message_id": card})
        self.answer(reply("Hôm qua cũng không."))
        self.assertEqual([item["you"] for item in self.talk.calls[1]["input"]["talk"]], ["Không có gì."])
        self.assertEqual(self.store.talk(2)["after"], 1)

    def test_work_that_looks_like_a_question_goes_to_the_inbox(self):
        self.send("nút Lưu bị lỗi rồi, em sửa được không?")
        self.answer(reply(kind="request"))
        self.assertIn("1 tin này là việc gì?", self.texts()[-1])
        self.assertEqual((self.store.waiting()[0]["text"], self.store.talk(1)["state"]), ("nút Lưu bị lỗi rồi, em sửa được không?", "work"))
        self.assertIn("new message", self.log)
        self.tap("talk:0")
        self.answer(reply("Tôi không tự sửa.", kind="request"))
        self.assertEqual((self.texts()[-1], self.store.waiting_count()), ("Tôi không tự sửa.", 0))

    def test_forwarded_message_is_never_a_question(self):
        self.send("em xem cái này được không?", forward_origin={"type": "hidden_user"})
        self.assertEqual((self.store.talks(), self.store.waiting_count()), ([], 1))

    def test_owner_says_that_it_was_work(self):
        self.send("sửa giúp anh cái nút được không?")
        self.answer(reply("Tôi chỉ trả lời."))
        self.tap("talktask:1")
        self.assertEqual(self.store.waiting_count(), 1)
        self.assertIn("inbox:web", self.keys())

    def test_question_below_the_card_of_a_task(self):
        self.task()
        self.tap("card:d1")
        card = self.store.draft(1)["card"]
        self.send("việc này lớn không?", reply_to_message={"message_id": card})
        self.answer(reply("Cỡ S."))
        self.assertEqual(self.talk.calls[0]["input"]["message_is_about"], "T-0001")
        self.assertEqual(self.keys(), ["talkfix:1"])
        self.step("talkfix:1", grounding(0))
        self.assertEqual(self.store.draft(1)["state"], "replaced")
        self.assertIn("việc này lớn không?", self.ask.calls[0]["text"])

    def test_code_question_reads_one_commit_and_checks_the_places(self):
        self.send("giờ của web tính ở đâu?")
        places = [{"path": "src/clock.py", "line": 2}, {"path": "src/ghost.py", "line": 1}, {"path": "../secret", "line": 1}]
        with mock.patch.object(repo, "github", side_effect=repo.RepoError("no gh")):
            self.answer(reply(look="code", repo="web", question="Where is the time?"), {"answer": "Ở file đồng hồ.", "places": places})
        text = self.texts()[-1]
        self.assertIn("• src/clock.py:2", text)
        self.assertNotIn("ghost", text)
        self.assertNotIn("secret", text)
        self.assertIn(f"Theo code của web ở main {git_head(self.path)[:8]}.", text)
        second = self.talk.calls[1]
        self.assertTrue(second["folder"].is_relative_to(self.store.folder), "a copy, not the folder of the owner")
        self.assertIn("first", second["input"]["git"]["last_commits"])
        self.assertEqual(second["input"]["git"]["pull_requests"], "Not available.")
        self.assertIn("Đang đọc code của web", self.texts()[-2])
        self.assertEqual([name for name, _ in self.state["sent"]][-2:], ["deleteMessage", "sendMessage"])

    def test_code_question_reads_the_newest_commit_and_does_not_change_the_copy_of_the_owner(self):
        """Regression: a copy of the owner was three weeks old, so the answer did not know the new code."""
        remote, copy = self.path, self.root / "copy"
        git(self.root, "clone", "-q", str(remote), str(copy))
        (remote / "src" / "new.py").write_text("x = 1\n")
        git(remote, "add", ".")
        git(remote, "commit", "-qm", "second")
        self.configs = [pipeline.Config(copy, "origin/main", name="web")]
        self.bot = self.make_bot()
        before = repo.git(copy, "for-each-ref")
        for _ in range(2):
            self.send("có gì mới trong code?")
            with mock.patch.object(repo, "github", return_value="[]"):
                self.answer(reply(look="code", repo="web"), {"answer": "Có file mới.", "places": [{"path": "src/new.py", "line": 1}]})
        self.assertIn("src/new.py:1", self.texts()[-1])
        self.assertIn("second", self.talk.calls[-1]["input"]["git"]["last_commits"])
        self.assertNotIn("có thể cũ", self.texts()[-1])
        self.assertEqual(repo.git(copy, "for-each-ref"), before)

        git(copy, "remote", "set-url", "origin", str(self.root / "gone"))
        self.send("có gì mới trong code?")
        with mock.patch.object(repo, "github", return_value="[]"):
            self.answer(reply(look="code", repo="web"), {"answer": "Không rõ.", "places": []})
        self.assertIn("nên bản này có thể cũ", self.texts()[-1])

    def test_order_that_names_a_task_gets_an_answer_with_the_buttons(self):
        self.task()
        self.send("T-0001 thêm nút quay lại")
        self.assertEqual((self.store.waiting_count(), self.ask.calls), (0, []))
        self.answer(reply("Bấm nút dưới để đổi task.", tasks=["T-0001"]))
        self.assertEqual(self.keys(), ["card:d1", "talkfix:1"])
        self.send("T-0009 làm sao rồi nhé")
        self.assertEqual(self.store.waiting_count(), 1, "this task does not exist")

    def test_message_that_names_a_task_is_not_new_work(self):
        self.task()
        self.task()
        self.send("so T-0001 với T-0002 giúp tôi được không?")
        self.answer(reply("Bấm \"Research and plan\".", kind="request", tasks=["T-0001"]))
        self.assertEqual((self.store.waiting_count(), self.store.draft(1)["state"], self.keys()[0]), (0, "draft", "card:d1"))

    def test_owner_selects_the_repository(self):
        self.send("nút Lưu gọi gì?")
        self.answer(reply(look="code", repo="other"))
        self.assertEqual((self.texts()[-1], self.keys()), (cards.WHICH_REPO, ["talkrepo:1:web", "talkrepo:1:server", "talktask:1"]))
        self.tap("talkrepo:1:server", 9)
        self.answer(reply(look="code", repo=""), {"answer": "Gọi API.", "places": []})
        self.assertIn("Gọi API.\n\nTheo code của server", self.texts()[-1])

    def test_web_question_starts_only_with_the_button(self):
        self.send("phí của A là bao nhiêu?")
        self.answer(reply(look="web"))
        self.assertEqual((self.texts()[-1], self.keys(), self.store.errands("done")), (cards.NEEDS_WEB, ["talkweb:1", "talktask:1"], []))
        self.step("talkweb:1", errand_base.RESEARCH)
        self.assertEqual(self.store.errands("done")[0]["kind"], "research")

    def test_no_quota_and_the_next_try(self):
        self.send("có gì mới?")
        self.answer(agents.NoQuota("talk", time.time() + 60))
        self.assertIn("hết hạn mức. Dự kiến có lại lúc", self.texts()[-1])
        self.tap("talkagain:1", 4)
        self.answer(reply("Không có gì."))
        self.assertEqual(self.texts()[-1], "Không có gì.")
        self.assertEqual((self.store.talk(1)["state"], self.store.get("held", "[]")), ("done", "[]"))

    def test_other_command_gets_a_short_answer_and_is_not_work(self):
        for text in ("/ask có gì mới?", "/viec", "/research phí của A?"):
            self.send(text)
            self.assertEqual(self.texts()[-1], cards.NO_COMMAND)
        self.assertEqual((self.store.talks(), self.store.waiting_count(), self.store.errands("waiting")), ([], 0, []))
        self.send("/api/users trả về lỗi 500")
        self.send("/login bị lỗi", forward_origin={})
        self.assertEqual(self.store.waiting_count(), 2, "a path and a forwarded message are work")

    def test_message_without_text_is_not_counted(self):
        self.push(voice={"file_id": "v"})
        self.push(text="đồng hồ bị trễ")
        self.bot.desk.take(self.bot._updates(0, 0))
        self.assertIn("1 tin này", self.texts()[-1])

    def test_start_puts_the_button_below_the_text_box(self):
        self.send("/start")
        self.assertEqual((self.texts()[-1], self.last()["reply_markup"]), (cards.HELP, cards.KEYBOARD))

    def test_question_from_new_messages_that_the_busy_bot_did_not_take(self):
        self.push(text="đồng hồ thế nào rồi nhỉ")
        self.bot.desk.take(self.bot._updates(0, 0))
        self.press("talk:0")
        self.bot.desk.take(self.bot._updates(2, 0))
        self.bot._take()
        self.assertEqual((self.store.talk(1)["question"], self.store.waiting_count(), self.store.news()), ("đồng hồ thế nào rồi nhỉ", 0, []))

    def test_same_update_gives_one_question(self):
        update = {"update_id": 5, "message": {"from": {"id": base.OWNER}, "chat": {"id": base.OWNER, "type": "private"}, "text": "có gì mới?"}}
        self.bot.desk.take([update])
        self.bot.desk.take([update])
        self.assertEqual(len(self.store.talks()), 1)

    def test_question_from_the_app_does_not_wait_for_the_other_work(self):
        self.assertTrue(talk.from_app(self.store, json.dumps({"id": "k1", "do": "ask", "note": "có gì mới?", "repo": ""})))
        self.assertFalse(talk.from_app(self.store, json.dumps({"id": "k2", "do": "plan", "number": 1})))
        self.assertFalse(talk.from_app(self.store, "no json"))
        self.answer(reply("Không."))
        row = self.store.talk(1)
        self.assertEqual((row["order"], row["answer"], self.texts()), ("k1", "Không.", []))

    def test_answers_from_the_app(self):
        self.task()
        self.ask.results = [grounding(0)]
        self.bot.order(json.dumps({"id": "k", "do": "correct", "number": 1, "task": "T-0001", "answers": {"0": "Bỏ hẳn", "1": ""}}))
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], "done")
        self.assertIn("Answer: Bỏ hẳn\nQuestion: Ai được xem?\nAnswer: You decide.", self.ask.calls[0]["text"])

    def test_answer_comes_during_long_work(self):
        """The thread that answers has its own store and its own agents."""
        self.task(draft(questions=[]))
        self.push(text="đang làm gì?")
        self.press("plan:1")
        seen = queue.Queue()

        def slow(_folder):
            for _ in range(200):
                if "Đang nghiên cứu." in self.texts():
                    break
                time.sleep(0.05)
            seen.put("Đang nghiên cứu." in self.texts())
            return research()
        self.ask.results = [slow, plan()]
        self.talk.results = [reply("Đang nghiên cứu.")]
        self.run_until(lambda: self.store.plan(1) is not None)
        self.assertTrue(seen.get(timeout=1))

    def test_news_and_the_button_come_one_time(self):
        self.run_until(lambda: True)
        self.assertEqual([row["text"] for row in self.last()["reply_markup"]["keyboard"][0]], ["Tasks"])
        self.run_until(lambda: True)
        self.assertEqual(self.texts().count(cards.NEWS), 1)


if __name__ == "__main__":
    unittest.main()
