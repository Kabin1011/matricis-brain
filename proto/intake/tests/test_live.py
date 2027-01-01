"""Exercise task conversations with local providers. No test contacts an account."""
import contextlib
import json
import queue
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_intake
import cards
import handoff
import live
import live_cli
import pipeline
from repo import git as repo_git
import telegram
import verify


class ConversationTests(test_intake.Base):
    def setUp(self):
        super().setUp()
        self.results = queue.Queue()
        self.calls = []
        self.bot = telegram.Bot(None, self.store, [pipeline.Config(self.root, name="web")], 7)
        self.chat = self.bot.live = live.Conversations(self.store, self.results.put, self.run_turn)
        self.chat.providers = ["claude", "codex"]
        self.chat.lead = None  # These tests are for a task that started without an orchestrator.
        self.addCleanup(self.chat.close)
        body = {"title": "Clock", "what": "Show date", "repo": "web", "questions": [], "missing": []}
        self.store.add_batch([], "c", [], [], [], [(body, []), (body, [])])
        self.failed, self.sessions = False, []

    def store_session(self):
        """Read the ID as the daemon reads it, from the file."""
        with contextlib.closing(sqlite3.connect(self.store.folder / "intake.db")) as db:
            return db.execute("SELECT json_extract(body,'$.live.session') FROM draft WHERE id=1").fetchone()[0]

    def run_turn(self, provider, folder, prompt, write, thread, review, update, cancel, own, session):
        self.calls.append((provider, write, thread, review, prompt))
        self.sessions.append((session, self.store_session()))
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
        self.assertTrue(self.calls[-1][1], "a check does not take the right to work away")
        self.order("review")
        check = self.finish()["verify"]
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
        self.assertEqual(self.finish()["previous_check"]["state"], "failed", "without git, the check can be about older files")
        self.assertEqual(self.calls[-1][1:4], (True, author, False))
        self.assertIn("Date missing", self.calls[-1][4])

    def work_in_git(self, act):
        """Let the agent do `act(folder, prompt)` in a real repository. Return the folder of each check."""
        repo, checks = self.root / "web", []
        repo.mkdir()
        self.git(repo, "init", "-q", "-b", "main")
        (repo / "a.txt").write_text("old")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "base")
        self.bot.configs["web"] = pipeline.Config(repo, name="web")

        def run(provider, folder, prompt, write, thread, review, *rest):
            checks.append((folder, prompt)) if review else act(folder, prompt) if write else None
            return ("PASS" if review else "Answer"), thread or str(uuid.uuid4())
        self.chat.run = run
        self.order("plan")
        self.order("approve", token=str(self.finish()["live"]["plan"]))
        self.finish()
        self.order("review")
        self.assertEqual(self.finish()["verify"]["state"], "passed")
        return repo, checks

    @staticmethod
    def git(folder, *args):
        return repo_git(folder, "-c", "user.name=t", "-c", "user.email=t@example.com", *args)

    def test_commit_and_deploy_after_a_check_that_passed(self):
        def act(folder, prompt):
            if "commit and deploy" in prompt:
                self.git(folder, "add", ".")
                self.git(folder, "commit", "-qm", "work")
            elif "one more" in prompt:
                (folder / "b.txt").write_text("more")
            else:
                (folder / "a.txt").write_text("new")
                (folder / "c.txt").write_text("new file")
        repo, _ = self.work_in_git(act)
        self.order("chat", note="commit and deploy")
        self.assertEqual(self.finish()["verify"]["state"], "passed", "a commit of the same files keeps the check")
        self.assertEqual(self.git(repo, "rev-list", "--count", "HEAD"), "2")
        self.order("chat", note="one more change")
        draft = self.finish()
        self.assertNotIn("verify", draft, "the check is about older files")
        self.assertEqual(draft["previous_check"]["state"], "passed")

    def test_the_check_gets_the_worktree_of_the_agent(self):
        for name in ("Web-T-0001", "fix-clock"):
            with self.subTest(name):
                self.setUp()
                place = self.root / name

                def act(folder, prompt):
                    self.git(folder, "worktree", "add", "-q", "-b", "fix", str(place))
                    self.git(folder, "worktree", "add", "-q", "-b", "other", str(self.root / "Web-T-0002"))
                repo, checks = self.work_in_git(act)
                self.assertEqual(checks[0][0].resolve(), place.resolve())
                self.assertIn(f"{place.name}\n", checks[0][1])
                self.git(repo, "worktree", "remove", str(place))
                self.assertEqual(live.places.find(repo, "T-0001", str(place)), repo, "a removed worktree is not used")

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

    def test_the_daemon_can_find_the_task_of_a_permission(self):
        self.order("plan", "claude")
        body = self.finish()
        first, stored = self.sessions[-1]
        self.assertEqual(uuid.UUID(first), uuid.UUID(stored))
        self.assertEqual(body["live"]["session"], "", "no turn runs now")
        self.assertIn("Claude in Chrome", self.calls[-1][4])
        self.assertIn("unless the current owner input", self.calls[-1][4])
        self.order("approve", "claude", token=str(body["live"]["plan"]))
        self.finish()
        self.assertEqual(self.sessions[-1], (self.calls[-1][2],) * 2, "a thread that continues keeps its ID")
        self.order("review", "claude")
        self.finish()
        self.assertEqual(self.sessions[-1], ("", ""), "a check cannot ask the owner")
        self.assertNotIn("unless the current owner input", self.calls[-1][4])

    def test_a_browser_test_is_only_on_request(self):
        self.order("plan", "claude")
        self.order("approve", "claude", token=str(self.finish()["live"]["plan"]))
        self.finish()
        self.assertIn("is not a standard step", self.calls[-1][4])
        self.order("review", "claude")
        self.finish()
        self.assertIn("is not a standard step", self.calls[-1][4])
        self.assertNotIn(live.BROWSER, self.calls[-1][4])
        press = "agent:review:1:claude:browser"
        self.assertIn(press, json.dumps(cards.buttons(self.store.draft(1))))
        with mock.patch.object(self.bot, "_reply"):
            self.bot._button({"data": press, "id": "12"})
        self.finish()
        self.assertTrue(self.calls[-1][3])
        self.assertTrue(self.calls[-1][4].endswith("Current owner input:\n" + live.BROWSER))

    def test_each_turn_gets_the_pictures_and_files_of_the_request(self):
        item = self.store.add_item("Date", test_intake.PNG, files=[("log.txt", b"late")])
        self.store.add_batch([item], "c", [], [], [], [({"title": "Date", "what": "Show date", "repo": "web", "questions": [],
                                                        "missing": []}, [])])
        self.order("plan", "claude", number=3)
        self.finish()
        place = self.store.folder / "tasks" / "T-0003"
        for name, data in (("1.png", test_intake.PNG), ("file-1-log.txt", b"late")):
            self.assertEqual((place / name).read_bytes(), data)
            self.assertIn(str(place / name), self.calls[-1][4])
        self.store.db.execute("UPDATE draft SET body=json_set(body,'$.live.stage','code') WHERE id=3")
        with mock.patch.object(handoff, "write_files", side_effect=OSError):
            self.assertEqual(self.order("review", "claude", number=3), "done")
        self.finish()
        self.assertIn("could not write the pictures", self.calls[-1][4])

    def test_verdict(self):
        def check(text):
            result = live.check_result(3, text, "done")
            return result["state"], len(result["items"])
        for text in ("PASS\nAll good.", "I read the page.\n\n**PASS**\nAll good.", "## PASS: all good"):
            self.assertEqual(check(text), ("passed", 0), text)
        self.assertEqual(check("I look at the button.\n\n**UNCERTAIN**: not seen in a browser."), ("passed", 1))
        for text in ("Looks good.", "The tests PASS.", "PASS\nFAIL", "FAIL\nDate missing.", "PASSED"):
            self.assertEqual(check(text), ("failed", 0), text)
        self.assertEqual(live.check_result(3, "PASS", "stopped")["state"], "error")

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
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(live_cli.codex_cli, "find_codex", return_value="codex"), \
                mock.patch.object(live_cli.claude_cli, "find_claude", return_value="claude"), \
                mock.patch.object(verify.shutil, "which", return_value="npx"), mock.patch.object(handoff, "HOOK", Path(__file__)):
            own = Path(folder, "agent")
            for name in ("claude", "codex"):
                self.assertIn(thread, live_cli.command(name, True, thread, False, own))
                self.assertNotIn("workspace-write", live_cli.command(name, False, "", True, own))
                with self.assertRaises(ValueError):
                    live_cli.command(name, True, "--bad", False, own)

            with mock.patch.object(live_cli.os, "name", "nt"):
                self.assertIn('windows.sandbox="unelevated"', live_cli.command("codex", False, "", False, own))

            def claude(write, review, old="", new=""):
                args = live_cli.command("claude", write, old, review, own, new)
                return args, args[args.index("--permission-mode") + 1], json.loads((own / "settings.json").read_text("utf-8"))
            args, mode, settings = claude(False, False, new=thread)
            self.assertEqual((mode, args[-2:]), ("plan", ["--session-id", thread]))
            self.assertIn("PermissionRequest", settings["hooks"])
            args, mode, settings = claude(True, False, old=thread)
            self.assertEqual((mode, args[-2:]), ("auto", ["--resume", thread]))
            for limit in ("--restricted", "--tools", "--strict-mcp-config", "--disallowedTools"):
                self.assertNotIn(limit, args)
            self.assertIn("--chrome", args)
            self.assertEqual(args[args.index("--allowedTools") + 1].split(","), [handoff.read_rule(Path(folder)), "mcp__browser"])
            self.assertIn("browser", json.loads(Path(args[args.index("--mcp-config") + 1]).read_text("utf-8"))["mcpServers"])
            self.assertIn("Bash(git push *)", settings["permissions"]["ask"])
            args, mode, settings = claude(False, True)
            self.assertEqual(mode, "auto")
            self.assertNotIn("hooks", settings, "a check does not wait for the owner")
            denied = args[args.index("--disallowedTools") + 1].split(",")
            self.assertLessEqual({"Edit", "Write", "Bash(git push *)", "PowerShell(git commit *)"}, set(denied))
        r = live_cli.Reply()
        r.read({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "He"}}})
        self.assertEqual(r.answer(), "He")
        r.read({"type": "stream_event", "parent_tool_use_id": "t", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "sub"}}})
        self.assertEqual(r.answer(), "He", "the words of a subagent are not the reply")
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
                                     lambda text, step: received.append(text), threading.Event(), Path.cwd())
        self.assertEqual(answer, "Done")
        self.assertIn("Done", received)

    def test_an_agent_can_write_before_it_reads_a_long_prompt(self):
        """The hooks of the owner write much text at the start. A pipe of Windows holds only 4 KB in each direction."""
        program = ("import sys,json; print(json.dumps(dict(type='system',subtype='hook_response',output='x'*200000)),flush=True); "
                   "n=len(sys.stdin.read()); print(json.dumps(dict(type='item.completed',item=dict(type='agent_message',text=str(n))))); "
                   "print(json.dumps(dict(type='turn.completed')))")
        with mock.patch.object(live_cli, "command", return_value=[sys.executable, "-c", program]), \
                mock.patch.object(live_cli.verify, "LIMIT_SECONDS", 10):
            answer, _ = live_cli.run("codex", Path.cwd(), "x" * 200000, False, "", True, lambda *_: None, threading.Event(), Path.cwd())
        self.assertEqual(answer, "200000")
