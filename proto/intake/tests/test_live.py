"""Exercise task conversations with local providers. No test contacts an account."""
import json
import queue
import sys
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_intake
import cards
import live
import live_cli
import pipeline
import telegram


class ConversationTests(test_intake.Base):
    def setUp(self):
        super().setUp()
        self.results = queue.Queue()
        self.calls = []
        self.bot = telegram.Bot(None, self.store, [pipeline.Config(self.root, name="web")], 7)
        self.chat = self.bot.live = live.Conversations(self.store, self.results.put, self.run_turn)
        self.chat.providers = ["claude", "codex"]
        self.addCleanup(self.chat.close)
        body = {"title": "Clock", "what": "Show date", "repo": "web", "questions": [], "missing": []}
        self.store.add_batch([], "c", [], [], [], [(body, []), (body, [])])
        self.failed = False

    def run_turn(self, provider, folder, prompt, write, thread, review, update, cancel):
        self.calls.append((provider, write, thread, review, prompt))
        update("", "Thinking")
        update("Partial", "Writing")
        if self.failed:
            raise RuntimeError("private error")
        return ("FAIL\nDate missing." if review else "Answer"), thread or str(uuid.uuid4())

    def order(self, action, provider="codex", note="", token="", number=1, key=""):
        self.bot.order(json.dumps({"id": key or uuid.uuid4().hex, "number": number, "task": f"T-{number:04}",
                                   "do": "agent_" + action, "note": note, "ask": token, "provider": provider}))
        return json.loads(self.store.get("replies"))[-1]["result"]

    def finish(self):
        self.chat.finish(self.results.get(timeout=8))
        return self.store.draft(1)["draft"]

    def test_discuss_plan_approve_work_check_change_close(self):
        self.assertEqual(self.order("chat", note="What is the scope?"), "done")
        self.finish()
        self.assertFalse(self.calls[-1][1])
        self.assertEqual(self.order("approve", token="1"), "stale_turn")
        self.assertEqual(self.order("plan"), "done")
        plan = self.finish()["live"]["plan"]
        self.assertTrue(self.calls[-1][2])
        self.assertEqual(self.order("approve", "claude", token=str(plan)), "stale_turn")
        self.assertEqual(self.order("approve", token=str(plan)), "done")
        self.assertEqual(self.bot._act("done", 1), "agent_busy")
        self.finish()
        self.assertTrue(self.calls[-1][1])
        author = self.calls[-1][2]
        self.assertEqual(self.order("review"), "done")
        self.assertEqual(self.order("approve", token="3"), "agent_busy")
        check = self.finish()["verify"]
        self.assertEqual(self.calls[-1][1:4], (False, "", True))
        self.assertEqual(check["state"], "failed")
        self.assertEqual(self.order("chat", note="Why?"), "done")
        self.finish()
        self.assertFalse(self.calls[-1][1])
        self.assertEqual(self.order("change", note="Fix it", token="old"), "stale_check")
        self.assertEqual(self.order("change", note="Fix it", token=check["session"]), "done")
        draft = self.finish()
        self.assertEqual(draft["previous_check"], check)
        self.assertNotIn("verify", draft)
        self.assertEqual(self.calls[-1][1:3], (True, author))
        self.assertIn("Date missing", self.calls[-1][4])
        self.assertEqual(self.bot._act("done", 1), "")
        self.assertEqual(self.order("chat", note="late"), "closed")
        self.assertEqual(self.order("reopen"), "done")
        self.assertEqual(self.store.draft(1)["state"], "working")

    def test_message_during_review_waits_for_the_author(self):
        self.order("plan")
        plan = self.finish()["live"]["plan"]
        self.order("approve", token=str(plan))
        self.finish()
        author = self.calls[-1][2]
        self.assertEqual(self.order("review"), "done")
        self.assertEqual(self.order("chat", note="Why?"), "done")
        self.assertTrue(self.finish()["live"]["busy"])
        self.assertEqual(self.finish()["verify"]["state"], "failed")
        self.assertEqual(self.calls[-1][1:4], (False, author, False))
        self.assertIn("Date missing", self.calls[-1][4])

    def test_queue_and_recovery(self):
        self.assertEqual(self.order("plan", key="k"), "done")
        self.assertEqual(self.order("plan", key="k"), "done")
        self.assertEqual(self.order("chat", note="Also show seconds"), "done")
        self.assertEqual(self.order("chat", "claude", "bad"), "agent_busy")
        result = self.results.get(timeout=8)
        self.assertEqual(self.store.db.execute("SELECT answer FROM conversation WHERE id=1").fetchone()[0], "Partial")
        self.chat.finish(result)
        self.assertTrue(self.store.draft(1)["draft"]["live"]["busy"])
        plan = self.finish()["live"]["plan"]
        self.assertEqual(len(self.calls), 2)
        self.assertIn("Also show seconds", self.calls[-1][4])
        self.assertEqual(self.order("approve", token="1"), "stale_turn")
        self.assertEqual(self.order("approve", token=str(plan)), "done")
        self.results.get(timeout=8)
        self.assertEqual(self.order("chat", note="queued"), "done")
        restarted = live.Conversations(self.store, self.results.put, self.run_turn)
        restarted.recover()
        self.assertFalse(self.store.draft(1)["draft"]["live"]["busy"])
        self.assertEqual([r[0] for r in self.store.db.execute("SELECT state FROM conversation ORDER BY id")],
                         ["done", "done", "interrupted", "interrupted"])

    def test_switch_provider_and_stop(self):
        self.order("plan")
        self.finish()
        self.assertEqual(self.order("plan", "claude", token="1"), "done")
        self.finish()
        self.assertEqual(self.calls[-1][:3], ("claude", False, ""))
        self.assertIn("Answer", self.calls[-1][4])
        self.assertEqual(self.order("chat", "claude", "First"), "done")
        self.assertEqual(self.order("chat", "claude", "Second"), "done")
        self.assertEqual(self.order("stop", "claude", token="3"), "done")
        self.assertFalse(self.finish()["live"]["busy"])
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.store.db.execute("SELECT state FROM conversation WHERE id=4").fetchone()[0], "cancelled")

    def test_failure_and_two_tasks(self):
        self.failed = True
        self.order("plan")
        live_state = self.finish()["live"]
        self.assertFalse(live_state["plan"])
        self.assertNotIn("private", live_state["error"])
        self.failed = False
        for number in (1, 2):
            self.assertEqual(self.order("plan", number=number, token="1" if number == 1 else ""), "done")
        self.assertEqual(len(self.chat.active), 2)
        self.finish()
        self.finish()
        self.assertFalse(self.chat.active)
        self.assertFalse(self.calls[-1][2])

    def test_telegram_approval_matches_the_plan(self):
        self.order("plan")
        body = self.finish()
        button = cards.buttons(self.store.draft(1))["inline_keyboard"][0][0]
        self.assertEqual(button["callback_data"], f"agent:approve:1:codex:{body['live']['plan']}")
        with mock.patch.object(self.bot, "_reply"):
            self.bot._button({"data": button["callback_data"], "id": "11"})
        self.finish()
        self.assertTrue(self.calls[-1][1])


class AdapterTests(unittest.TestCase):
    def test_commands_and_replies(self):
        thread = str(uuid.uuid4())
        with mock.patch.object(live_cli.codex_cli, "find_codex", return_value="codex"), \
                mock.patch.object(live_cli.claude_cli, "find_claude", return_value="claude"):
            for name in ("claude", "codex"):
                self.assertIn(thread, live_cli.command(name, True, thread, False))
                args = live_cli.command(name, False, "", True)
                self.assertNotIn("workspace-write", args)
                self.assertNotIn("Write", " ".join(args))
                with self.assertRaises(ValueError):
                    live_cli.command(name, True, "--bad", False)
        r = live_cli.Reply()
        r.read({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "He"}}})
        self.assertEqual(r.answer(), "He")
        r.read({"type": "assistant", "message": {"content": [{"type": "text", "text": "Hello"}]}})
        self.assertEqual(r.answer(), "Hello")
        r.read({"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "SECRET"}})
        self.assertNotIn("SECRET", r.answer())
        r.read({"type": "item.completed", "item": {"type": "agent_message", "text": "World"}})
        self.assertIn("World", r.answer())
        self.assertFalse(r.complete)

    def test_stream_from_a_real_process(self):
        received = []
        program = "import sys,json; sys.stdin.read(); print(json.dumps(dict(type='item.completed',item=dict(type='agent_message',text='Done')))); print(json.dumps(dict(type='turn.completed')))"
        with mock.patch.object(live_cli, "command", return_value=[sys.executable, "-c", program]):
            answer, _ = live_cli.run("codex", Path.cwd(), "hello", False, "", True,
                                     lambda text, step: received.append(text), threading.Event())
        self.assertEqual(answer, "Done")
        self.assertIn("Done", received)
