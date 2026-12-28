"""Tests of the front desk, of the research and of the changes in Notion. No test uses the network, except to this computer."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

import test_intake as base
from test_intake import BUG_FORM, OWNER, PNG, draft, extraction, git, revised, shown

import agents
import cards
import claude_cli
import errands
import handoff
import notion
import pipeline
import repo
import talk
import telegram

PAGE = "0123456789abcdef0123456789abcdef"
PAGE_LINK = f"https://www.notion.so/Fix-login-{PAGE}"
URL = "https://docs.example.com/price?x=1"


def call(tool, given, text="", failed=False, number=0):
    return {"id": f"c{number}", "tool": tool, "input": given, "text": text, "failed": failed}


def answer(*findings, **more):
    return {"title": "Phí của cổng thanh toán", "answer": "Dùng A.", "advice": "Chọn A.", "summary": "A costs less.",
            "findings": [{"claim": "A costs 2 %.", "url": url, "quote": quote} for url, quote in findings],
            "options": [], "against": [], "unknown": [], "next": ["Add A to the shop."], "reply": "Anh ơi, nên dùng A.", **more}


FETCH = call("WebFetch", {"url": "https://www.docs.example.com/price/?x=1"}, "The fee is  2 % of\neach payment.")
SEARCH = call("WebSearch", {"query": "fees"}, 'Links: [{"title":"B","url":"https://b.example.com/fees"}]')
RESEARCH = (answer((URL, "The fee is 2 % of each payment")), [SEARCH, FETCH])


def change(**given):
    return {"page_id": PAGE, "command": "update_properties", "properties": {"Status": "Done", "Due": None}, **given}


def said(*changes, **more):
    """Return the words of the model about its calls."""
    return {"title": "Đổi Notion", "place": "", "changes": list(changes), "question": "", "asks_place": False, "choices": [], **more}


def proposal(*changes, question="", read=PAGE_LINK):
    trace = [call(notion.PREFIX + "fetch", {"id": PAGE}, f"The page {read}")]
    trace += [call(notion.PREFIX + "update-page", given, "refused", True, number) for number, given in enumerate(changes, 1)]
    words = [{"page": "Fix login", "url": PAGE_LINK, "now": "Status: Doing"} for _ in changes]
    return said(*words, title="Chuyển Fix login sang Done", question=question), trace


SOURCE, HOME, TEAM = "a" * 32, "b" * 32, "c" * 32
SPRINT_LINK, HOME_LINK = f"https://app.notion.com/p/{'d' * 32}?pvs=204", f"https://app.notion.com/p/{HOME}?pvs=204"
# The same form as the results of the connector.
READ_PLACES = [
    call(notion.PREFIX + "list-pages", {"source": "recent"}, json.dumps({"results": [{"type": "page", "url": HOME_LINK, "title": "Shop Team"}]})),
    call(notion.PREFIX + "get-teams", {}, json.dumps({"joinedTeams": [{"type": "team", "id": TEAM, "name": "Shop HQ"}], "otherTeams": []})),
    call(notion.PREFIX + "fetch", {"id": SPRINT_LINK}, json.dumps({"title": "Sprint Work", "url": SPRINT_LINK, "text":
         f'<data-source url="collection://{SOURCE}" database-url="{SPRINT_LINK}">\nThe title of this Data Source is: Sprint Work\n'})),
]


def new_page(place="", parent=None, title="thử Matricis", **more):
    given = {"pages": [{"properties": {"title": title}, "content": "xin chào"}], "allow_async": True, **({"parent": parent} if parent else {})}
    trace = [*READ_PLACES, call(notion.PREFIX + "create-pages", given, "refused", True, 9)]
    return said({"page": "", "url": "", "now": ""}, place=place, **more), trace


class Server(base.TelegramServer):
    """A Bot API that has other files than pictures."""

    def do_GET(self):
        self._reply(self.server.state.get("download", PNG))


class ErrandBase(base.BotBase):
    """A bot with two repositories, as on the computer of the owner."""

    def setUp(self):
        with mock.patch.object(base, "TelegramServer", Server):
            super().setUp()
        self.ask.results = []
        self.path = self.make_repo()
        for name, value in (("user.name", "t"), ("user.email", "t@t")):
            git(self.path, "config", name, value)
        self.configs = [pipeline.Config(self.path, "main", name="web"), pipeline.Config(self.path, "main", name="server")]
        self.bot = self.make_bot()

    def step(self, data="", *results):
        self.ask.results += results
        if data:
            self.press(data)
        self.bot.step()

    def send(self, text, **more):
        self.push(text=text, **more)
        self.bot.step()

    def ask_errand(self, button, text, *results):
        """Send a message that is not a question to Claude, and select what it is for."""
        self.send(text, forward_origin={})
        self.step(f"{button}:0", *results)

    def keys(self, index=-1):
        """Return the data of the buttons of a message that has buttons."""
        found = [body["reply_markup"]["inline_keyboard"] for _, body in self.state["sent"] if body.get("reply_markup", {}).get("inline_keyboard")]
        return [key.get("callback_data") or key["url"] for line in found[index] for key in line]

    def notes(self):
        """Return the texts that the phone shows when a button is pressed."""
        return [text for text in self.texts("answerCallbackQuery") if text]


class DeskTests(ErrandBase):
    def test_question_comes_at_once_and_stays_one_question(self):
        self.send("Đồng hồ bị trễ")
        self.assertIn("1 tin này là việc gì?", self.texts()[-1])
        self.assertEqual(self.keys(), ["talk:0", "inbox:web", "inbox:server", "web:0", "notion:0", "clear:0"])
        self.push(photo=[{"file_id": "large"}])
        self.send("Anh thấy trên mobile")
        self.assertIn("3 tin này", self.texts()[-1])
        self.assertEqual(len([name for name, _ in self.state["sent"] if name == "deleteMessage"]), 1, "the old question goes away")
        self.assertEqual(self.ask.calls, [])

    def test_owner_removes_the_messages(self):
        self.send("nhầm")
        self.step("clear:0")
        self.assertEqual((self.store.waiting_count(), self.store.drafts(), self.store.get("inbox")), (0, [], ""))
        self.assertIn("Đã bỏ 1 tin", self.texts()[-1])

    def test_desk_answers_while_the_bot_works(self):
        """Regression: Telegram gave an error for a late answer, and the bot then lost the button."""
        self.send(BUG_FORM)
        self.step("inbox:web")
        seen = {}

        def work():
            self.ask.watch = lambda: None
            desk = telegram.Desk(self.api, telegram.Store(self.store.folder), OWNER, lambda: self.now + 200)
            before = len(self.state["updates"])
            self.push(text="/tasks")
            self.push(text="Thêm một việc nữa nè")
            self.press("reject:1")
            desk.take(self.state["updates"][before:])
            seen.update(texts=self.texts(), notes=self.notes(), keys=self.keys(-1))
            self.state["fail"] = {"answerCallbackQuery": 400}  # It is too late to answer now.
            desk.store.close()

        self.send("giá của A?", forward_origin={})
        self.ask.watch = work
        self.step("web:0", RESEARCH)
        self.assertIn("Đang làm: R-0001 tìm trên web, đã 3 phút.", seen["texts"][-2])
        self.assertIn("• T-0001, sẵn sàng để làm: The clock is late", seen["texts"][-2])
        self.assertIn("1 tin này là việc gì?", seen["texts"][-1])
        self.assertIn("Tôi đang làm việc khác (R-0001 tìm trên web)", seen["notes"][-1])
        self.bot.step()
        self.assertEqual(self.store.draft(1)["state"], "rejected")
        self.assertEqual(self.store.waiting_count(), 1)

    def test_state_shows_a_card_again(self):
        self.send(BUG_FORM)
        self.step("inbox:web")
        first = self.store.draft(1)["card"]
        self.send("/tasks")
        self.assertIn("Tôi đang rảnh.", self.texts()[-1])
        self.assertEqual(self.keys(), ["card:d1"])
        self.step("card:d1")
        self.assertIn("T-0001", self.texts()[-1])
        self.assertGreater(self.store.draft(1)["card"], first)
        for data in ("card:d99", "card:x", "card:"):
            self.step(data)

    def test_state_without_work(self):
        self.send("/tasks")
        self.assertIn("Tôi đang rảnh.\n" + cards.NO_WAITING, self.texts()[-1])

    def test_message_that_the_bot_cannot_read_gets_an_answer(self):
        self.push(voice={"file_id": "v"}, message_id=5)
        self.bot.step()
        self.assertIn("tin thoại", self.texts()[-1])
        self.push(animation={"file_id": "g"}, document={"file_id": "g", "file_name": "a.mp4"})
        self.bot.step()
        self.assertIn("ảnh động", self.texts()[-1])
        self.assertEqual(self.store.waiting_count(), 0)
        self.push(video={"file_id": "v"}, caption="Bị lỗi ở đây")
        self.bot.step()
        self.assertTrue(any("chưa xem được video" in text for text in self.texts()))
        self.assertEqual(self.store.waiting()[0]["text"], "Bị lỗi ở đây")

    def test_text_file(self):
        self.state["download"] = "Lỗi 500 ở /login".encode()
        self.push(document={"file_id": "p", "file_name": "Log.TXT", "file_size": 30})
        self.bot.step()
        self.assertEqual(self.store.waiting()[0]["text"], "[Log.TXT]\nLỗi 500 ở /login")

    def test_other_file_waits_for_the_task(self):
        self.state["download"] = b"%PDF"
        self.push(document={"file_id": "p", "file_name": "a b.pdf", "mime_type": "application/pdf"}, caption="xem trang 2")
        self.bot.step()
        [item] = self.store.waiting()
        self.assertEqual((item["text"], item["file"]), ("xem trang 2\n[a b.pdf]", "a b.pdf"))

    def test_package_of_the_page_makes_one_task(self):
        self.state["download"] = base.package(BUG_FORM, ("ảnh.png", PNG), ("server.log", b"500"))
        self.push(document={"file_id": "p", "file_name": "bug-report.zip"})
        self.bot.step()
        self.step("inbox:web")
        [row] = self.store.drafts()
        self.assertEqual([name for name, _ in self.store.files_of([row])], ["ảnh.png", "server.log"])
        self.assertIn("Đã nhận kèm: 0 ảnh, 2 file", self.texts()[-1])
        self.assertEqual(self.ask.calls, [])

    def submitted(self, data, **message):
        """Press a button below a form that the receiver sent."""
        message = message or {"document": {"file_id": "p", "file_name": "request.zip"}, "caption": "Yêu cầu mới từ form:\n\nBug report: Đồng hồ bị trễ\n\n" + BUG_FORM[:90]}
        self.press(data)
        self.state["updates"][-1]["callback_query"]["message"] = {"message_id": 50, **message}
        self.bot.step()

    def test_submitted_form_waits_for_accept(self):
        self.state["download"] = base.package(BUG_FORM, ("ảnh.png", PNG))
        self.submitted("formyes")
        self.assertEqual([item["text"] for item in self.store.waiting()], [BUG_FORM])
        [edit] = [body for name, body in self.state["sent"] if name == "editMessageCaption"]
        self.assertTrue(edit["caption"].startswith(cards.FORM_ACCEPTED))
        self.assertNotIn("reply_markup", edit)
        self.assertIn(cards.PICK.format(n=1), self.texts())
        self.step("inbox:web")
        self.submitted("formyes")
        self.submitted("formno")
        self.assertEqual((len(self.store.drafts()), self.store.waiting_count(), self.texts()[-1]), (1, 0, cards.CLOSED))

    def test_submitted_form_that_the_owner_rejects(self):
        self.submitted("formno")
        self.assertEqual((self.store.waiting_count(), self.store.drafts()), (0, []))
        self.assertTrue(any(body.get("caption", "").startswith(cards.FORM_REJECTED) for _, body in self.state["sent"]))

    def test_submitted_form_that_telegram_does_not_give(self):
        self.submitted("formyes", date=0)
        self.assertEqual(self.texts()[-1], cards.FORM_TOO_OLD)
        self.state["fail"] = {"getFile": 502}
        self.submitted("formyes")
        self.state["fail"] = {}
        self.bot.step()
        self.assertEqual((self.texts()[-1], self.store.waiting_count()), (cards.FORM_AGAIN, 0))

    def test_reply_to_a_card_with_a_file_adds_it_to_the_task(self):
        self.send(BUG_FORM)
        self.step("inbox:web")
        self.state["download"] = b"500"
        for more in ({"document": {"file_id": "p", "file_name": "server.log"}}, {"photo": [{"file_id": "a"}], "caption": "ảnh mới"}):
            card = self.store.open_drafts()[0]["card"]
            self.push(**more, reply_to_message={"message_id": card})
            self.bot.step()
        [row] = self.store.open_drafts()
        self.assertEqual((self.store.files_of([row]), self.store.pictures_of([row])), ([("server.log", b"500")], (b"500",)))
        self.assertEqual((row["draft"]["notes"], self.store.waiting_count(), self.ask.calls), (["ảnh mới"], 0, []))

    def test_file_that_telegram_does_not_give(self):
        self.state["fail"] = {"getFile": 400}
        self.push(photo=[{"file_id": "large"}], message_id=9)
        self.bot.step()
        self.assertEqual(self.texts()[-1], cards.NOT_LOADED)
        self.assertEqual(self.store.news(), [])

    def test_steps_use_one_silent_message(self):
        self.send(BUG_FORM)
        self.step("inbox:web")
        start = len(self.state["sent"])
        with mock.patch.object(handoff, "_start", return_value="s1"), mock.patch.object(claude_cli, "find_claude", return_value="claude"):
            self.step("open:1")
        steps = [(name, body) for name, body in self.state["sent"][start:] if name in ("sendMessage", "editMessageText", "deleteMessage")
                 and "đang" in body.get("text", "") or name == "deleteMessage"]
        self.assertEqual([name for name, _ in steps][:2], ["sendMessage", "deleteMessage"])
        self.assertTrue(steps[0][1]["disable_notification"])

    def test_menu_and_two_threads(self):
        ready = threading.Event()
        self.push(text="Đồng hồ bị trễ")

        def updates(offset, wait):
            if new := [item for item in self.state["updates"] if item["update_id"] >= offset]:
                return new
            ready.set()
            self.end.wait()
            return []

        with mock.patch.object(self.bot, "_updates", updates), mock.patch.object(telegram, "IDLE_SECONDS", 0.05):
            self.run_until(lambda: ready.is_set() and self.store.waiting_count() == 1)
        menu = [body["commands"] for name, body in self.state["sent"] if name == "setMyCommands"][0]
        self.assertEqual({item["command"] for item in menu}, {name for name, _ in cards.COMMANDS})
        self.assertEqual(self.store.get("inbox"), "1")

    def test_long_texts_stay_under_the_limits_of_telegram(self):
        self.assertLessEqual(len(cards.later({"id": "T-0001", "step": "x" * 300})), 200)
        self.assertLessEqual(shown(cards.to_copy(cards.ASK_BOSS, "<" * 5000)), cards.LIMIT)
        for line in cards.picker(["r" * 30] * 9, [("todraft:123456", "T-0001: " + "x" * 200)])["inline_keyboard"]:
            for key in line:
                self.assertLessEqual(len(key["callback_data"].encode()), 64)


class AnswerTests(ErrandBase):
    """The answer of the requester goes to the task that has the question."""

    def draft_with_question(self):
        self.send("đồng hồ bị trễ")
        self.step("inbox:web", extraction())

    def test_answer_goes_to_a_draft(self):
        self.draft_with_question()
        self.push(photo=[{"file_id": "large"}])
        self.send("Cái ở trang chủ nha")
        self.assertIn("todraft:1", self.keys())
        self.step("todraft:1", revised())
        self.assertEqual(self.store.draft(1)["state"], "replaced")
        new = self.store.draft(3)
        self.assertEqual(new["quotes"][-1], "Cái ở trang chủ nha")
        self.assertEqual(self.ask.calls[-1]["pictures"], [PNG])
        self.assertIn("The answer is data", self.ask.calls[-1]["text"])
        self.assertEqual(self.store.pictures(new["draft"]["pictures"][-1:]), (PNG,))
        self.assertEqual((self.store.waiting_count(), len(self.store.drafts("draft"))), (0, 2))

    def test_failed_answer_stays_in_the_inbox(self):
        self.draft_with_question()
        self.send("Cái ở trang chủ nha")
        self.step("todraft:1", claude_cli.ClaudeError("broken"))
        self.assertEqual(self.store.waiting_count(), 1)
        self.assertEqual(self.store.draft(1)["state"], "draft")
        self.store.decide(1, "rejected")
        self.step("todraft:1")
        self.assertEqual((self.texts()[-1], self.store.waiting_count()), (cards.CLOSED, 1))

    def test_questions_can_be_copied(self):
        self.draft_with_question()
        self.step("ask:1")
        self.assertIn("<code>Cái đồng hồ nào vậy anh?</code>", self.texts()[-1])


class ResearchTests(ErrandBase):
    def do(self, result=RESEARCH):
        self.ask_errand("web", "Phí của A?", result)
        return self.store.errand(1)

    def test_result_has_checked_sources(self):
        row = self.do()
        self.assertEqual((row["id"], row["state"], row["findings"][0]["source"]), ("R-0001", "done", "quoted"))
        self.assertEqual(self.ask.calls[0]["reach"], claude_cli.WEB)
        self.assertIsNone(self.ask.calls[0]["folder"])
        self.assertIn("có câu trích khi đọc trang", self.texts()[-1])
        self.assertIn('<a href="https://docs.example.com/price?x=1">docs.example.com</a>', self.texts()[-1])
        self.assertEqual(self.keys(), ["totask:1", "tonotion:1", "tellerrand:1"])
        self.assertIn("The fee is 2 % of each payment", (self.store.folder / "reports" / "R-0001.md").read_text(encoding="utf-8"))
        self.assertEqual(self.store.waiting_count(), 0)

    def test_sources_that_the_program_cannot_prove(self):
        findings = [{"url": url, "quote": quote} for url, quote in [
            (URL, "The fee is 9 %"), (URL, ""), ("https://b.example.com/fees", "x"), ("https://made.up/", "x"), ("javascript:alert(1)", "x"), ("https://[bad", "x"), ("none", "")]]
        errands.check_sources(findings, [SEARCH, FETCH, call("WebFetch", {"url": "https://made.up/"}, "error", True),
                                         call("WebFetch", {}, "x"), call("WebSearch", {}, "https://[bad")])
        self.assertEqual([item["source"] for item in findings], ["opened", "opened", "listed"] + ["unknown"] * 4)
        self.assertEqual(findings[-1]["url"], "")

    def test_next_question_knows_the_first_result(self):
        self.do()
        self.push(text="Còn B thì sao?", reply_to_message={"message_id": self.store.errand(1)["card"]})
        self.ask.results = [RESEARCH]
        self.bot.step()
        given = json.loads(self.ask.calls[-1]["text"])
        self.assertEqual((given["request"], given["before"][0]["note_of_the_owner"]), ("Phí của A?", "Còn B thì sao?"))
        self.assertEqual((self.store.errand(1)["state"], self.store.errand(2)["id"]), ("done", "R-0002"))

    def test_result_becomes_a_task_or_a_message(self):
        self.do()
        self.step("tellerrand:1")
        self.assertIn("<code>Anh ơi, nên dùng A.</code>", self.texts()[-1])
        self.step("totask:1")
        self.assertIn("Add A to the shop.", self.store.waiting()[0]["text"])
        self.assertIn("việc gì?", self.texts()[-1])
        self.step("tonotion:1", proposal(change()))
        self.assertIn("Save this research report", json.loads(self.ask.calls[-1]["text"])["request"])

    def test_error_and_a_second_try(self):
        row = self.do(claude_cli.ClaudeError("No network."))
        self.assertEqual(row["state"], "failed")
        self.assertIn("No network.", self.texts()[-1])
        self.assertEqual(self.keys(), ["errand:1", "refuse:1"])
        self.step("errand:1", RESEARCH)
        self.assertEqual(self.store.errand(1)["state"], "done")
        self.step("errand:1")
        self.assertEqual(self.texts()[-1], cards.CLOSED)

    def test_messages_of_the_inbox(self):
        self.push(photo=[{"file_id": "large"}], caption="So sánh giúp anh")
        self.bot.step()
        self.step("web:0", RESEARCH)
        self.assertEqual((self.ask.calls[0]["pictures"], self.store.errand(1)["request"]), ([PNG], "So sánh giúp anh"))
        self.step("web:0")
        self.assertIsNone(self.store.errand(2))

    def test_stop_in_the_middle(self):
        number = self.store.add_errand("research", {"request": "x", "title": "x", "pictures": []})
        self.bot.recover()
        self.assertEqual(self.store.errand(number)["state"], "failed")
        self.assertIn(cards.INTERRUPTED, self.texts()[-1])

    def test_without_quota_the_question_waits(self):
        fake = base.FakeAgents(self.ask)
        self.bot._ask = agents.Agents(self.store, run=fake, clock=lambda: self.now)
        fake.limits = {"sonnet": 5000.0, "opus": 5000.0}
        row = self.do()
        self.assertEqual(row["state"], "running")
        self.assertIn("R-0001: tạm dừng ở bước tìm trên web", self.texts()[-1])
        self.bot.recover()
        self.assertEqual(self.store.errand(1)["state"], "running", "a question that waits for quota did not fail")
        fake.limits, self.now = {}, 5001.0
        self.bot.step()
        self.assertEqual(self.keys(), ["go:errand:1"])
        self.step("go:errand:1")
        self.assertEqual(self.store.errand(1)["state"], "done")


class NotionTests(ErrandBase):
    def do(self, *given, **more):
        self.ask_errand("notion", "chuyển Fix login sang Done", proposal(*given, **more))
        return self.store.errand(1)

    def approve(self, run):
        """Press the button. `run` gets the folder of the guard, and it is the work of the model and of Notion."""
        self.ask.results = [lambda folder: run(self.store.folder / "notion" / "N-0001")]
        self.press("write:1")
        self.bot.step()
        return self.store.errand(1)

    @staticmethod
    def guard(folder, event):
        done = subprocess.run([sys.executable, "-I", str(base.INTAKE / "notion_guard.py"), str(folder)],
                              input=event if isinstance(event, bytes) else json.dumps(event).encode(), capture_output=True)
        return done.returncode, json.loads(done.stdout)["hookSpecificOutput"] if done.stdout else {}

    def test_card_shows_the_refused_calls(self):
        row = self.do(change())
        self.assertEqual((row["id"], row["state"], row["calls"][0]["input"]), ("N-0001", "waiting", change()))
        for text in ("Đổi thuộc tính", "Status: Done", "Due: (trống)", "Hiện tại: Status: Doing", PAGE_LINK):
            self.assertIn(text, self.texts()[-1])
        self.assertEqual(self.keys(), ["write:1", "refuse:1"])
        reach = self.ask.calls[0]["reach"]
        self.assertFalse(set(reach.allowed) & {notion.PREFIX + name for name in notion.WRITE})

    def test_approved_change_is_written_one_time(self):
        self.do(change())

        def run(folder):
            event = {"tool_name": notion.PREFIX + "update-page", "tool_use_id": "t1", "tool_input": {"page_id": "other"}}
            code, answer = self.guard(folder, event)
            self.assertEqual((code, answer["permissionDecision"], answer["updatedInput"]), (0, "allow", change()))
            self.assertEqual(self.guard(folder, dict(event, tool_use_id="t2"))[1]["permissionDecision"], "deny")
            return {"done": True}, [dict(call(notion.PREFIX + "update-page", {}, f'{{"page_id":"{PAGE}"}}'), id="t1"),
                                    dict(call(notion.PREFIX + "update-page", {}, "denied", True), id="t2")]

        row = self.approve(run)
        self.assertEqual((row["state"], row["calls"][0]["state"], row["calls"][0]["url"]), ("done", "done", PAGE_LINK))
        self.assertIn("Đã ghi", self.texts()[-1])
        self.step("write:1")
        self.assertEqual(self.texts()[-1], cards.CLOSED)

    def test_guard_refuses_all_other_calls(self):
        folder = self.root / "guard"
        folder.mkdir()
        event = {"tool_name": notion.PREFIX + "update-page", "tool_use_id": "t1"}
        self.assertEqual(self.guard(folder, event)[0], 2, "no file")
        (folder / "approved.json").write_text("{broken")
        self.assertEqual(self.guard(folder, event)[0], 2)
        (folder / "approved.json").write_text(json.dumps([{"number": 0, "tool": notion.PREFIX + "create-pages", "input": {}}]))
        self.assertEqual(self.guard(folder, b"no json")[0], 2)
        self.assertEqual(self.guard(folder, event)[1]["permissionDecision"], "deny")
        self.assertEqual(self.guard(folder, dict(event, tool_name="Bash"))[1]["permissionDecision"], "deny")
        self.assertFalse(list(folder.glob("used-*")))

    def test_change_without_a_call_can_start_again(self):
        self.do(change())
        row = self.approve(lambda folder: claude_cli.ClaudeError("Notion is not connected."))
        self.assertEqual((row["state"], row["calls"][0]["state"]), ("waiting", "open"))
        self.assertTrue(any("not connected" in text for text in self.texts()))
        self.assertIn("write:1", self.keys())

    def test_break_after_the_call_is_not_repeated(self):
        self.do(change())

        def run(folder):
            self.guard(folder, {"tool_name": notion.PREFIX + "update-page", "tool_use_id": "t1"})
            return claude_cli.ClaudeError("The command did not stop.")

        row = self.approve(run)
        self.assertEqual((row["state"], row["calls"][0]["state"]), ("failed", "sent"))
        self.assertIn("chưa rõ kết quả", "".join(self.texts()))
        self.assertNotIn("write:1", self.keys())
        # A second try reads Notion again and makes a new proposal, without the marks of the old one.
        self.step("errand:1", proposal(change()))
        self.assertEqual(self.store.errand(1)["state"], "waiting")
        self.assertFalse((self.store.folder / "notion" / "N-0001").exists())

    def test_calls_that_the_owner_cannot_approve(self):
        other = "f" * 32
        row = self.do(change(page_id=other), change(command="replace_content", new_str="x"), change(allow_deleting_content=True))
        self.assertEqual((row["calls"], len(row["warnings"])), ([], 3))
        self.assertTrue(row["question"])
        self.assertEqual(self.keys(), ["refuse:1"])

    def test_write_before_the_approval_is_an_error(self):
        with self.assertRaisesRegex(claude_cli.ClaudeError, "before the approval"):
            errands.proposal(said(), [call(notion.PREFIX + "update-page", change(), "ok")], "")

    def ask_for(self, text, result):
        self.ask_errand("notion", text, result)
        return max(self.store.errands("waiting"), key=lambda row: row["number"])

    def test_new_page_without_a_place_gives_a_question(self):
        """Regression: the bot put the page at a place that the owner did not choose, and the owner could not find it."""
        text = "tạo ra 1 trang mới trên notion tên thử Matricis"
        for given in (new_page(), new_page('""'), new_page("trên notion"), new_page("Sprint Work", {"data_source_id": SOURCE})):
            with self.subTest(place=given[0]["place"]):
                row = self.ask_for(text, given)
                self.assertEqual((row["calls"], row["question"], row["ask_place"]), ([], errands.WHERE, True))
                self.assertNotIn(f"write:{row['number']}", self.keys())
        self.assertEqual(row["choices"], [{"name": "Sprint Work", "url": SPRINT_LINK}], "the guess of the model is a choice only")
        self.assertEqual(self.keys(), ["choose:4:0", "choose:4:1", "refuse:4"])

    def test_button_answers_the_question_about_the_place(self):
        asked = said(question="Lưu ở đâu?", asks_place=True, choices=[
            {"name": "x", "url": SPRINT_LINK}, {"name": "Shop", "url": HOME_LINK}, {"name": "Invented", "url": f"https://www.notion.so/{'e' * 32}"}])
        row = self.ask_for("tạo trang thử Matricis", (asked, READ_PLACES))
        self.assertEqual([item["name"] for item in row["choices"]], ["Sprint Work", "Shop Team"], "the names come from Notion")
        self.assertIn("bấm nút hoặc reply", self.texts()[-1])
        self.step("choose:1:0", new_page("Sprint Work", {"data_source_id": SOURCE}))
        row = self.store.errand(2)
        self.assertIn(f"Nơi lưu: Sprint Work {SPRINT_LINK}", self.ask.calls[-1]["text"])
        self.assertEqual((row["state"], row["calls"][0]["place"], row["calls"][0]["url"]), ("waiting", "Sprint Work", SPRINT_LINK))
        self.assertIn(f'Nơi lưu: <a href="{SPRINT_LINK}">Sprint Work</a>', self.texts()[-1])
        self.step("choose:1:1")
        self.assertEqual(self.texts()[-1], cards.CLOSED, "the old question is closed")

    def test_button_for_a_private_page(self):
        self.ask_for("tạo trang thử Matricis", new_page())
        self.step("choose:1:0", new_page("trang riêng (private)"))
        self.assertEqual(self.store.errand(2)["calls"][0]["place"], notion.PRIVATE)
        self.assertIn("Nơi lưu: mục Private", self.texts()[-1])

    def test_place_in_the_words_of_the_owner(self):
        for text, place, parent, name in [
            ("tạo trang thử trong sprint work", "Sprint Work", {"data_source_id": SOURCE}, "Sprint Work"),
            ("tạo trang thử ở Shop Team", "ở Shop Team", {"page_id": HOME}, "Shop Team"),
            ("tạo trang thử ở teamspace Shop HQ", "teamspace Shop HQ", {"teamspace_id": TEAM}, "Shop HQ"),
            ("tạo trang thử trong Sprint Work", "", {"data_source_id": SOURCE}, "Sprint Work"),
            ("tạo 1 trang riêng tên thử", "trang riêng", None, notion.PRIVATE),
            ("create a private page named test", "", None, notion.PRIVATE),
        ]:
            with self.subTest(place=place):
                self.assertEqual([item["place"] for item in self.ask_for(text, new_page(place, parent))["calls"]], [name])
        row = self.ask_for("tạo trang thử ở Shop Team", new_page("Shop Team"))
        self.assertEqual((row["calls"], row["ask_place"]), ([], True), "the owner named a place, but the call has none")

    def test_lost_words_of_the_name_come_back(self):
        """Regression: the owner wrote "tên thử Matricis", and the model made the page "Matricis"."""
        for words, title, name in [
            ("tạo trang tên thử Matricis, nội dung: xin chào", "Matricis", "thử Matricis"),
            ("tạo trang tên là Thử Matricis trong Sprint Work", "Matricis", "Thử Matricis"),
            ('create a page called "test Matricis" on Shop Team', "Matricis", "test Matricis"),
            ("tạo trang tên trang là Matricis", "Matricis", "Matricis"),
            ("đặt tên cho nó là Matricis", "Matricis", "Matricis"),
            ("tạo trang tên Matricis cho team", "Matricis", "Matricis"),
            ("tạo trang tên thử Matricis", "Ghi chú", "Ghi chú"),
            ("trang A tên thử X, trang B tên thử Y", "X", "X"),
            ("tạo trang ghi chú họp", "họp", "họp"),
        ]:
            with self.subTest(words=words):
                made = {"tool": notion.PREFIX + "create-pages", "input": {"pages": [{"properties": {"Work Item": title, "Status": "Done"}}]}}
                notion.keep_name(made, words)
                self.assertEqual(made["input"]["pages"][0]["properties"], {"Work Item": name, "Status": "Done"})
        row = self.ask_for("tạo trang tên thử Matricis ở Shop Team", new_page("Shop Team", {"page_id": HOME}, title="Matricis"))
        self.assertIn("Tên trang: thử Matricis", self.texts()[-1])
        self.assertEqual(notion.title(row["calls"][0]), "thử Matricis")

    def test_note_about_the_workspace_can_name_the_place(self):
        self.ask_errand("notion", "nhớ: trang mới để ở Shop Team")
        self.assertEqual(len(self.ask_for("tạo trang thử", new_page("Shop Team", {"page_id": HOME}))["calls"]), 1)

    def test_report_of_the_bot_names_no_place(self):
        self.ask_errand("web", "phí?", (answer(answer="Xem Sprint Work"), []))
        self.step("tonotion:1", new_page("Sprint Work", {"data_source_id": SOURCE}))
        self.assertEqual((self.store.errand(2)["calls"], self.store.errand(2)["ask_place"]), ([], True))

    def test_written_page_has_a_button_that_opens_it(self):
        row = self.ask_for("tạo trang thử Matricis ở Shop Team", new_page("Shop Team", {"page_id": HOME}))
        self.assertNotIn("allow_async", row["calls"][0]["input"], "in the background, Notion gives no address")

        def run(folder):
            self.guard(folder, {"tool_name": notion.PREFIX + "create-pages", "tool_use_id": "t1"})
            return {"done": True}, [dict(call(notion.PREFIX + "create-pages", {}, json.dumps({"pages": [{"url": PAGE_LINK}]})), id="t1")]

        row = self.approve(run)
        self.assertEqual((row["state"], row["calls"][0]["made"], row["calls"][0]["url"]), ("done", PAGE_LINK, HOME_LINK))
        self.assertEqual(self.keys(), [PAGE_LINK])
        two = {**row, "calls": [row["calls"][0], {**row["calls"][0], "made": HOME_LINK, "input": {"pages": [{"properties": {"Work Item": "x"}}]}}]}
        self.assertEqual([line[0]["text"] for line in cards.open_buttons(two)], ["Open: thử Matricis", "Open: trang mới"])
        for text in ("Tên trang: thử Matricis", "Nơi lưu: <a", "Shop Team"):
            self.assertIn(text, self.texts()[-1])

    def test_names_come_from_the_results(self):
        page = json.dumps({"title": "Shop Team", "url": HOME_LINK, "text":
                           f'<database url="{SPRINT_LINK}" data-source-url="collection://{SOURCE}" inline="false">\nSprint Work\n</database>\n<database url="x" />'})
        search = json.dumps({"results": [{"id": PAGE, "title": "Fix login", "url": PAGE_LINK, "path": "Shop Team / Sprint Work"}]})
        names = notion.known([call(notion.PREFIX + "fetch", {"id": HOME}, page), call(notion.PREFIX + "search", {}, search),
                              call(notion.PREFIX + "fetch", {"id": TEAM}, page, True), call(notion.PREFIX + "fetch", {}, "[1]")])
        self.assertEqual(names, {HOME: ("Shop Team", HOME_LINK), "d" * 32: ("Sprint Work", SPRINT_LINK), SOURCE: ("Sprint Work", SPRINT_LINK),
                                 PAGE: ("Shop Team / Sprint Work / Fix login", PAGE_LINK)})

    def test_answer_makes_a_new_proposal(self):
        self.do(question="Trang nào: A hay B?")
        self.assertIn("Trang nào: A hay B?", self.texts()[-1])
        self.push(text="A", reply_to_message={"message_id": self.store.errand(1)["card"]})
        self.ask.results = [proposal(change())]
        self.bot.step()
        self.assertEqual((self.store.errand(1)["state"], self.store.errand(2)["state"]), ("replaced", "waiting"))
        self.assertEqual(self.store.errand(2)["id"], "N-0001", "a correction keeps the id")
        self.assertEqual(talk._closed(self.store, "N-0001")["state"], "waiting")
        # A second correction also keeps it, and the next new errand gets the next number.
        third = errands.follow(self.store, self.store.errand(2), "Đổi nữa")
        new = self.store.add_errand("research", {"request": "x", "title": "x", "pictures": []})
        self.assertEqual([self.store.errand(number)["id"] for number in (third, new)], ["N-0001", "R-0002"])
        self.assertIn("Trang nào: A hay B?", self.ask.calls[-1]["text"])

    def test_note_of_the_owner_goes_to_each_later_request(self):
        self.ask_errand("notion", "Nhớ: task của tôi ở database Sprint Work")
        self.assertIn("Sprint Work", self.texts()[-1])
        self.assertIsNone(self.store.errand(1))
        self.do(change())
        self.assertEqual(json.loads(self.ask.calls[0]["text"])["note_of_the_owner_about_the_workspace"], "task của tôi ở database Sprint Work")
        self.bot.order(json.dumps({"id": "k", "do": "add", "note": "nhớ:", "kind": "notion"}))
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], "remembered")
        self.assertEqual(self.store.get("notion_note"), "")

    def test_long_change_comes_as_a_file(self):
        with mock.patch.object(telegram.Api, "send_file") as send:
            self.do(change(command="insert_content", content="x" * 900, properties=None))
        self.assertIn("x" * 900, send.call_args[0][2].decode())
        self.assertIn("Đọc file đi kèm", self.texts()[-1])

    def test_card_with_much_text_is_sent_and_names_the_file(self):
        many = {"pages": [{"properties": {f"Name {number}": "<&>" * 60 for number in range(12)}, "content": "y" * 900}] * 5}
        calls = [{"tool": notion.PREFIX + "create-pages", "input": many, "number": number, "state": "open", "page": "p" * 80,
                  "url": PAGE_LINK, "now": "n" * 300} for number in range(errands.MOST_CHANGES)]
        for count in (1, len(calls)):
            row = {"id": "N-0001", "number": 1, "kind": "notion", "state": "waiting", "title": "t" * 200, "calls": calls[:count],
                   "question": "q" * 900, "warnings": ["w" * 300] * 5}
            self.assertLessEqual(shown(cards.errand_card(row)), cards.LIMIT)
            self.assertIn("Đọc file đi kèm", cards.errand_card(row))
            self.assertTrue(cards.needs_file(row))

    def test_stop_while_writing(self):
        self.do(change())
        self.store.move_errand(1, "waiting", "writing")
        self.bot.recover()
        self.assertEqual(self.store.errand(1)["state"], "failed")
        self.assertIn("có thể đã ghi một phần", self.texts()[-1])

    def test_all_kinds_of_a_change_have_a_text(self):
        for name, given, words in [
            ("create-comment", {"page_id": PAGE, "markdown": "Xong"}, ("Thêm bình luận", ["Xong"])),
            ("create-pages", {"pages": [{"properties": {"title": "A", "Tags": ["x", "y"]}, "content": "B"}]},
             ("Tạo 1 trang mới", ["Tên trang: A", "Tags: x, y", "Nội dung: B"])),
            ("update-page", change(command="update_content", content_updates=[{"old_str": "a", "new_str": ""}]), ("Sửa chữ trong trang", ["a -> (xoá)"])),
        ]:
            self.assertEqual(notion.show({"tool": notion.PREFIX + name, "input": given}), words)


class AppErrandTests(ErrandBase):
    """The window of the app gives the same orders, also without Telegram."""

    def order(self, do, number=0, task="", *results, **more):
        self.ask.results = list(results)
        self.bot.order(json.dumps({"id": "k", "do": do, "number": number, "task": task, **more}))
        reply = json.loads(self.store.get("replies"))[-1]
        return reply["result"], reply["errand"] or reply["number"]

    def test_research_and_notion_without_telegram(self):
        self.bot.api = self.bot.desk.api = None
        self.assertEqual(self.order("add", 0, "", RESEARCH, note="Phí của A?", kind="research"), ("done", "R-0001"))
        self.assertEqual(self.order("again", 1, "R-0001", RESEARCH, note="Còn B?"), ("done", "R-0002"))
        self.assertEqual(self.order("tonotion", 2, "R-0002", proposal(change())), ("done", "N-0003"))
        self.assertEqual(self.order("write", 3, "R-0003")[0], "closed")
        self.assertEqual(self.order("go", note="write:3")[0], "closed")
        self.assertEqual(self.store.errand(3)["state"], "waiting")
        self.assertEqual(self.order("refuse", 3, "N-0003")[0], "done")
        self.assertEqual(self.order("totask", 1, "R-0001", extraction(), repo="web"), ("done", 1))

    def test_inbox(self):
        self.store.add_item("Phí của A?", None)
        self.assertEqual(self.order("read", 0, "", RESEARCH, kind="research"), ("done", "R-0001"))
        self.assertEqual(self.order("clear"), ("nothing", 0))
        self.store.add_item("nhầm", None)
        self.assertEqual((self.order("clear")[0], self.store.waiting_count()), ("done", 0))


class ReachTests(unittest.TestCase):
    """The command line decides what a call can reach."""

    @staticmethod
    def line(reach):
        return claude_cli.command("claude", "sonnet", "f", {}, "", reach, "settings.json")

    @staticmethod
    def value(line, name):
        return line[line.index(name) + 1]

    def test_web_call_has_no_file_and_no_connector(self):
        line = self.line(claude_cli.WEB)
        self.assertEqual((self.value(line, "--tools"), self.value(line, "--allowedTools")), ("WebSearch,WebFetch",) * 2)
        self.assertIn("--strict-mcp-config", line)
        self.assertEqual((self.value(line, "--permission-mode"), self.value(line, "--setting-sources")), ("dontAsk", ""))

    def test_notion_calls(self):
        line = self.line(notion.READER)
        self.assertEqual(self.value(line, "--tools"), "")
        allowed = self.value(line, "--allowedTools")
        for name in notion.WRITE:
            self.assertNotIn(notion.PREFIX + name, allowed.split(","))
            self.assertNotIn(notion.PREFIX + name, self.value(line, "--disallowedTools").split(","), "the model must see it")
        update = notion.PREFIX + "update-page"
        writer = notion.writer(Path("x"), {update})
        line = self.line(writer)
        self.assertNotIn("--allowedTools", line)
        self.assertNotIn(update, self.value(line, "--disallowedTools").split(","))
        self.assertIn(notion.PREFIX + "create-pages", self.value(line, "--disallowedTools").split(","))
        self.assertEqual(writer.settings["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"], "block")

    def test_trace(self):
        def line(**event):
            return json.dumps(event)
        start = line(type="system", subtype="init", mcp_servers=[{"name": notion.SERVER, "status": "needs-auth"}])
        with self.assertRaisesRegex(claude_cli.ClaudeError, "not connected"):
            claude_cli.trace(start, notion.SERVER)
        output = "\n".join([
            start, "noise", line(type="assistant", message={"content": [
                {"type": "tool_use", "id": "1", "name": "WebFetch", "input": {"url": "u"}},
                {"type": "tool_use", "id": "2", "name": "WebFetch", "input": {}}, {"type": "tool_use", "id": "3", "name": "StructuredOutput", "input": {}}]}),
            line(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "1", "content": [{"type": "text", "text": "page"}]}]}),
            line(type="user", message={"content": "text"})])
        self.assertEqual([(item["id"], item["text"], item["failed"]) for item in claude_cli.trace(output)], [("1", "page", False), ("2", "", True)])

    def test_codex_gets_no_errand(self):
        with self.assertRaises(claude_cli.ClaudeError):
            agents.run("codex", "", "", [], {}, reach=claude_cli.WEB)
        for step in ("web", "notion", "write"):
            self.assertFalse([name for name in agents.STEPS[step] if name.startswith("codex")])


if __name__ == "__main__":
    unittest.main()
