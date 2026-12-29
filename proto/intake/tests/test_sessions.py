"""Tests for the decisions of the owner about a session of Claude Code. Run: python -m unittest discover -s proto/intake/tests"""
import hmac
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cards  # noqa: E402
import desk  # noqa: E402
import sessions  # noqa: E402
from store import Store  # noqa: E402
from telegram_api import TelegramError  # noqa: E402

OWNER = 7
ZONE = {"question": "Which <zone>?", "options": [{"label": "UTC", "description": "Same for all"}, {"label": "Local", "description": "Browser"}]}
PAGES = {"question": "Which pages?", "multiSelect": True, "options": [{"label": "Home"}, {"label": "Login"}, {"label": "About"}]}


class FakeApi:
    def __init__(self):
        self.calls, self.files, self.count, self.down = [], [], 100, False

    def call(self, method, **values):
        if self.down:
            raise TelegramError("no connection")
        self.calls.append((method, values))
        self.count += method == "sendMessage"
        return {"message_id": self.count}

    def send_file(self, _owner, name, data):
        self.files.append((name, data))


def ask(name, kind, text="", **more):
    return {"id": name, "kind": kind, "text": text, "cut": 0, **more}


def waits(one, number=2, stage="code", **more):
    return {"number": number, "id": f"T-{number:04d}", "title": "Clock", "repo": "Stride", "session": {"ask": one, "stage": stage}, **more}


class SessionsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name))
        self.addCleanup(self.store.close)
        self.now, self.api = 1000.0, FakeApi()
        self.phone = sessions.Phone(self.api, OWNER, Path(folder.name), lambda: self.now)
        self.desk = desk.Desk(self.api, self.store, OWNER, lambda: self.now, self.phone)
        patch = mock.patch.dict(sessions._link, {"key": "key", "url": "http://127.0.0.1:1", "token": "t"}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def show(self, *items):
        self.phone.show(self.store, list(items))

    def orders(self):
        return [(entry["id"], json.loads(entry["order"])) for entry in json.loads(self.store.get("session_orders") or "[]")]

    def last(self):
        """Return the last text and its buttons."""
        values = self.api.calls[-1][1]
        rows = (values.get("reply_markup") or {}).get("inline_keyboard", [])
        return values.get("text", ""), {key["text"]: key["callback_data"] for row in rows for key in row}

    def press(self, text):
        self.api_calls = len(self.api.calls)
        self.desk.take([{"update_id": len(self.api.calls), "callback_query": {
            "id": "q", "from": {"id": OWNER}, "data": self.last()[1][text], "message": {"message_id": self.api.count}}}])

    def write(self, text, card=0, **more):
        self.desk.take([{"update_id": 900 + len(self.api.calls), "message": {
            "message_id": 5, "from": {"id": OWNER}, "chat": {"type": "private"}, "text": text,
            **({"reply_to_message": {"message_id": card}} if card else {}), **more}}])

    def test_the_signature_is_the_one_that_the_daemon_checks(self):
        sessions._sign(self.store, "a", {"do": "allow"})
        [entry] = json.loads(self.store.get("session_orders"))
        # The daemon has the same example (`only_a_signed_order_counts` in asks.rs).
        self.assertEqual(entry["order"], '{"do": "allow"}')
        self.assertEqual(entry["mac"], hmac.new(b"key", b'a\n{"do": "allow"}', "sha256").hexdigest())
        sessions._link.clear()
        self.assertFalse(sessions._sign(self.store, "b", {"do": "allow"}))

    def test_a_check_that_could_not_confirm_all_does_not_say_passed(self):
        points = [{"text": "One", "result": "met"}, {"text": "Two", "result": "cannot tell"}, {"text": "Three", "result": "cannot tell"}]
        verify = {"state": "passed", "code": True, "commits": 1, "items": points, "waits": []}
        self.show(waits(ask("1", "report", "Ready."), verify=verify))
        text = self.last()[0]
        self.assertIn("Kiểm tra độc lập không thấy lỗi, nhưng 2 trên 3 điều kiện chưa xác nhận được.", text)
        self.assertIn("nhưng 2 trên 3 điều kiện CHƯA XÁC NHẬN.", text)
        self.assertNotIn("ĐẠT.", text)
        self.assertNotIn("đã đạt", text)
        self.show(waits(ask("1", "report", "Ready."), verify={**verify, "items": points[:1]}))
        self.assertIn("Kiểm tra độc lập: ĐẠT.", self.last()[0])
        self.show(waits(ask("1", "report", "Ready."), verify={**verify, "code": False, "commits": 0, "items": points[:2]}))
        self.assertIn("nhưng 1 trên 2 điểm CHƯA XÁC NHẬN.", self.last()[0])

    def test_a_message_starts_a_session_that_stopped(self):
        with self.store.db as db:
            db.execute("INSERT INTO batch VALUES(1,0,'','[]','[]','[]')")
            db.execute("INSERT INTO draft(id,batch,state,body,quotes,changed) VALUES(2,1,'working',?,'[]',0)", (json.dumps({"session": "s1"}),))
        waker, item = sessions.Waker(lambda number: f"repo {number}", lambda: self.now), waits(None)
        with mock.patch.object(sessions, "waiting", lambda: [item]), mock.patch.object(sessions.handoff, "wake") as wake:
            def look(seconds, times):
                self.now += seconds
                waker.look(self.store)
                self.assertEqual(wake.call_count, times)
            look(0, 0)
            item["session"]["message"] = {"text": "Push it", "lost": False}
            look(0, 0)
            look(sessions.WAKE_SECONDS - 1, 0)  # A session that waits takes it in this time.
            look(1, 1)
            wake.assert_called_with("repo 2", "s1")
            look(sessions.START_SECONDS - 1, 1)  # The session starts.
            look(1, 2)
            for times in (3, 3):
                look(sessions.START_SECONDS, times)
            item["session"]["message"] = {"text": "Push it now", "lost": False}
            look(0, 3)
            look(sessions.WAKE_SECONDS, 4)
            item["session"]["message"]["lost"] = True  # The owner knows it now, and can select "Open again".
            look(sessions.WAKE_SECONDS, 4)

    def test_the_app_gives_the_key_and_the_decisions(self):
        def give(**order):
            return sessions.from_app(self.store, json.dumps({"id": "k", **order}))
        sessions._link.clear()
        self.assertTrue(give(do="link", url="http://127.0.0.1:9", token="abc", key="SECRET"))
        self.assertTrue(give(do="reply", ask="1", note="", answers={"0": "UTC", "1": ""}))
        self.assertTrue(give(do="allow", ask="2", note="", answers=None) and give(do="deny", ask="3", note="Change b"))
        self.assertTrue(give(do="say", ask="4", note="Push it"))
        self.assertFalse(give(do="correct", number=1) or sessions.from_app(self.store, "no json"))
        self.assertEqual([(name, order["do"]) for name, order in self.orders()], [("1", "reply"), ("2", "allow"), ("3", "deny"), ("4", "say")])
        self.assertEqual(self.orders()[0][1]["answers"], {"0": "UTC", "1": ""})
        self.assertEqual(self.orders()[3][1]["text"], "The owner says: Push it")
        for number in range(30):
            give(do="allow", ask=str(number))
        self.assertEqual(len(self.orders()), sessions.KEPT_ORDERS)
        self.assertNotIn(b"SECRET", b"".join(path.read_bytes() for path in self.store.folder.iterdir() if path.is_file()))

    def test_owner_answers_questions_on_the_phone(self):
        item = waits(ask("1", "question", questions=[ZONE, PAGES, ZONE]))
        self.show(item)
        self.show(item)
        self.assertEqual([method for method, _ in self.api.calls], ["sendMessage"], "one card for one item")
        self.assertIn("1/3. Which &lt;zone&gt;?", self.last()[0])
        self.press("Local")
        self.assertIn("2/3. Which pages?", self.last()[0])
        self.press("About")
        self.press("Home")
        self.assertIn("[x] About", self.last()[1])
        self.press("OK")
        self.assertEqual(self.orders(), [])
        self.write("Giờ của máy chủ", card=self.api.count)
        self.assertEqual(self.orders(), [("1", {"do": "reply", "answers": {"0": "Local", "1": "Home, About", "2": "Giờ của máy chủ"}})])
        self.assertIn("Đã gửi: Local; Home, About; Giờ của máy chủ", self.last()[0])
        self.assertEqual(self.last()[1], {})
        self.show(item)  # The session takes it in the next second.
        self.show()
        self.assertIn("Đã gửi", self.last()[0])

    def test_owner_approves_a_plan_or_says_what_to_change(self):
        self.show(waits(ask("1", "plan", "1. Change a." + "x" * 9000), stage="plan"))
        self.assertEqual(self.api.files[0][0], "T-0002-plan.md")
        self.assertLessEqual(len(self.last()[0]), 4096 + 200)
        self.press("Change")
        self.write("Đổi bước 1")
        self.assertEqual(self.orders(), [("1", {"do": "deny", "text": "Đổi bước 1"})])
        self.show(waits(ask("2", "plan", "1. Change b."), stage="plan"))
        self.press("Approve")
        self.assertEqual(self.orders()[-1], ("2", {"do": "allow"}))
        self.assertEqual(len(self.orders()), 2)
        self.desk.take([{"update_id": 1, "callback_query": {"id": "q", "from": {"id": 666}, "data": "s:2:allow"}}])
        self.assertEqual(len(self.orders()), 2, "a different person")

    def test_a_push_waits_for_the_independent_check(self):
        push = ask("1", "permission", "git -C x push origin a", tool="Bash", about="Push")
        self.show(waits(push, verify={"state": "runs"}))
        self.assertNotIn("Allow", self.last()[1])
        self.assertIn(cards.CHECK_STATE["runs"], self.last()[0])
        self.assertEqual(self.phone.button(self.store, "1:allow"), "closed")
        self.show(waits(push, verify={"state": "failed", "summary": "One fault", "items": [
            {"text": "A", "result": "met"}, {"text": "B <b>", "result": "not met"}]}))
        self.assertEqual([method for method, _ in self.api.calls[-2:]], ["deleteMessage", "sendMessage"], "the result makes a sound")
        self.assertIn("One fault", self.last()[0])
        self.assertIn("KHÔNG đạt: B &lt;b&gt;", self.last()[0])
        self.press("Allow")
        self.assertEqual(self.orders(), [("1", {"do": "allow"})])
        self.show(waits(ask("2", "permission", "npm test", tool="Bash"), verify={"state": "runs"}))
        self.assertIn("Allow", self.last()[1])
        self.assertNotIn(cards.CHECK_STATE["runs"], self.last()[0])

    def test_a_manual_check_never_offers_a_push(self):
        report = ask("1", "report", "No record.")
        self.show(waits(report, can_check=True))
        self.assertEqual(self.last()[1]["Start check"], "check:2")
        self.assertNotIn("Ask for update", self.last()[1])
        self.show(waits(report, verify={"state": "runs", "manual": True}))
        self.assertNotIn("Done", self.last()[1])
        self.show(waits(report, can_check=True, verify={"state": "passed", "manual": True}))
        self.assertNotIn("Push", self.last()[1])
        self.assertIn("Request changes", self.last()[1])
        self.assertIn("Done", self.last()[1])

    def test_owner_reads_the_report_and_says_the_next_thing(self):
        report = ask("1", "report", "All done.")
        self.show(waits(report, verify={"state": "runs"}), waits(ask("2", "report", ""), 3))
        self.assertEqual(self.api.calls, [], "the check runs, and the other session has nothing to say")
        self.show(waits(report))
        self.assertIn(cards.NO_COMMIT, self.last()[0])
        self.assertIn("ĐỌC BÁO CÁO RỒI QUYẾT ĐỊNH", self.last()[0])
        self.assertIn("Ask for update", self.last()[1], "a session without a record can look again")
        self.assertIn("done:2", self.last()[1].values())
        for verify in (None, {"state": "passed", "commits": 0}):
            self.show(waits(report, verify=verify))
            self.assertNotIn("Push", self.last()[1])
            self.assertEqual(self.phone.button(self.store, "1:push"), "closed", "there is nothing to push")
        self.assertIn("XEM KẾT QUẢ RỒI BẤM DONE", self.last()[0])
        self.assertNotIn("Ask for update", self.last()[1])
        self.show(waits(report, stage="plan"))
        self.assertNotIn("Ask for update", self.last()[1])
        self.assertNotIn("blockquote", self.last()[0], "the plan has no approval, so no step is known")
        action = {"who": "Owner", "what": "Run the migration <b>", "seen": "The table has rows"}
        self.show(waits(report, verify={"state": "passed", "code": True, "commits": 1, "waits": [action]}))
        self.assertIn("1. Owner: Run the migration &lt;b&gt;", self.last()[0], "a task can need a push and an action")
        self.assertNotIn("Ask for update", self.last()[1])
        self.assertEqual(self.phone.button(self.store, "1:again"), "closed")
        self.press("Push")
        self.assertEqual(self.orders(), [("1", {"do": "say", "text": "The owner says: " + sessions.PUSH})])
        lost = {**waits(None), "session": {"ask": None, "message": {"text": "The owner says: go", "lost": True}}}
        self.show(lost)
        self.show(lost)
        self.assertEqual(sum("chưa nhận tin" in values.get("text", "") for _, values in self.api.calls), 1)

    def test_owner_did_the_open_action_of_a_task_without_a_commit(self):
        action = {"who": "", "what": "Add credits", "seen": "The log has no 429"}
        verify = {"state": "runs", "code": False, "commits": 0, "waits": [action], "summary": "S"}
        self.show(waits(ask("1", "report", "No quota."), verify=verify))
        self.assertEqual(self.api.calls, [], "the check of the conclusion runs")
        self.show(waits(ask("1", "report", "No quota."), verify={**verify, "state": "failed"}))
        self.assertIn(cards.DOUBT_STATE["failed"], self.last()[0])
        self.assertIn("1. Add credits", self.last()[0])
        self.assertNotIn("Push", self.last()[1])
        self.assertIn("ĐỌC LỖI TRƯỚC", self.last()[0])
        self.show(waits(ask("1", "report", "No quota."), verify={**verify, "state": "passed"}))
        step, rest = self.last()[0].split("</blockquote>")
        self.assertIn("VIỆC CẦN LÀM BÂY GIỜ", step)
        self.assertIn("1. Add credits\n<i>Xong khi: The log has no 429</i>", step)
        self.assertNotIn("Add credits", rest, "the card says it one time")
        self.press("Ask for update")
        self.assertEqual(self.orders(), [("1", {"do": "say", "text": "The owner says: " + sessions.AGAIN})])

    def test_the_page_says_the_same_words_as_the_bot(self):
        page = (Path(sessions.__file__).resolve().parents[2] / "crates/matricisd/ui/tasks.html").read_text(encoding="utf-8")
        for words in (sessions.AGAIN, sessions.PUSH):
            self.assertIn(words, page)

    def test_a_decision_that_does_not_arrive_comes_back(self):
        item = waits(ask("1", "plan", "1. Change a."), stage="plan")
        self.show(item)
        self.press("Approve")
        self.show(item)
        self.assertNotIn("Approve", self.last()[1])
        self.now += sessions.LATE_SECONDS + 1
        self.show(item)
        self.assertIn(cards.SESSION_LATE, self.last()[0])
        self.press("Approve")
        self.assertEqual(len(self.orders()), 2)
        self.show()
        self.assertEqual(self.phone.button(self.store, "1:allow"), "closed")

    def test_a_card_stays_after_a_new_start_and_a_lost_connection(self):
        item = waits(ask("1", "permission", "npm test", tool="Bash"))
        self.api.down = True
        self.assertRaises(TelegramError, self.show, item)
        self.api.down = False
        self.show(item)
        card = self.api.count
        self.phone = sessions.Phone(self.api, OWNER, self.store.folder, lambda: self.now)
        self.show(item)
        self.assertEqual((self.api.count, self.phone.of_card(card)), (card, "1"))
        self.show()
        self.assertIn("Đã xử lý", self.last()[0])
        self.assertEqual(self.store.get("session_cards"), "{}")

    def test_the_check_does_not_speak_as_the_owner(self):
        items = [waits(ask("9", "report", "Done"), 4), waits(ask("8", "plan", "x"), 5)]
        with mock.patch.object(sessions, "waiting", lambda: items):
            self.assertTrue(sessions.to_session(self.store, 4, "B is not met"))
            self.assertFalse(sessions.to_session(self.store, 5, "x") or sessions.to_session(self.store, 6, "x"))
        self.assertIn("not an approval of the owner: B is not met", self.orders()[0][1]["text"])


if __name__ == "__main__":
    unittest.main()
