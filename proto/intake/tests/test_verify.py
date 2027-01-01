"""Tests of the separate check of a finished work. No test opens a real session."""
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_intake  # noqa: E402
import claude_cli  # noqa: E402
import handoff  # noqa: E402
import pipeline  # noqa: E402
import repo  # noqa: E402
import sessions  # noqa: E402
import verify  # noqa: E402

DONE_WHEN = ["The clock is new", "The date stays"]


def result(first="met", second="met", faults=(), good=True):
    return {"items": [{"number": 1, "result": first, "proof": "clock.py:1"}, {"number": 2, "result": second, "proof": "test"}],
            "checks_pass": good, "checks": "npm test: pass", "used": "Opened the page.", "faults": list(faults), "also": ["An old fault."]}


class CheckBase(test_intake.Base):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.base = repo.git(self.repo, "rev-parse", "HEAD")
        (self.repo / "src" / "clock.py").write_text("a = 2\n")
        test_intake.git(self.repo, "commit", "-qam", "second")
        self.now, self.results, self.calls, self.told, self.hears = 1000.0, [], [], [], True
        self.checker = verify.Checker(self.store, lambda row: self.repo, handoff.read_rule, self.to_author,
                                      clock=lambda: self.now, run=self.run_session)

    def to_author(self, number, text):
        if self.hears:
            self.told.append((number, text))
        return self.hears

    def run_session(self, row, work, text, session, again):
        self.calls.append({"id": row["id"], "work": work, "text": text, "session": session, "again": again})
        answer = self.results.pop(0)
        answer = answer() if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return answer, {"cost_usd": 0.321}

    def add(self):
        body = {"title": "Clock", "repo": "web", "done_when": DONE_WHEN, "questions": [], "missing": []}
        number = self.store.add_batch([], "c", [], [], [], [(body, ["q"])])[0]
        self.store.start_work(number, f"author-{number}", "small")
        folder = self.checker.folder(self.store.draft(number))
        folder.mkdir(parents=True)
        (folder / "task.md").write_text("Do task T-0001.\n- A rule.\n\n# Clock\n\nThe clock is late.", encoding="utf-8")
        return number

    def write(self, number, **fields):
        path = verify.work_file(self.checker.folder(self.store.draft(number)))
        path.write_text(json.dumps({"folder": str(self.repo), "base": self.base, "answers": "", "start": "", **fields}), encoding="utf-8")
        self.written = getattr(self, "written", 5000) + 10
        os.utime(path, (self.written, self.written))

    def state(self, number):
        return self.store.draft(number)["draft"].get("verify", {})

    def check(self, number):
        """Run the loop of the bot until the check has no thread."""
        end = time.time() + 20
        self.checker.look()
        while self.checker._job and time.time() < end:
            time.sleep(0.01)
            self.checker.look()
        self.assertIsNone(self.checker._job)
        return self.state(number)


class CheckTests(CheckBase):
    def test_check_without_a_record_needs_no_live_author(self):
        number = self.add()
        row = self.store.draft(number)
        self.results = [result("not met"), result("cannot tell"), result()]
        notices = []
        self.checker._notify = notices.append
        self.assertTrue(verify.request_check(self.store, row, self.now))
        self.assertFalse(verify.request_check(self.store, row, self.now), "an old card")
        self.assertFalse(verify.request_check(self.store, self.store.draft(number), self.now))
        first = self.check(number)
        self.assertEqual((first["state"], self.told, notices), ("failed", [], [number]))
        self.assertNotIn("commits", first)
        self.assertIn("current files", self.calls[0]["text"])
        self.assertIn("1. The clock is new", self.calls[0]["text"])
        self.assertNotIn("git diff", self.calls[0]["text"])
        self.assertTrue(verify.request_check(self.store, self.store.draft(number), self.now))
        self.assertIn("not confirmed", self.check(number)["summary"])
        self.write(number)
        self.assertFalse(verify.request_check(self.store, self.store.draft(number), self.now))
        self.assertEqual(self.check(number)["commits"], 1, "the work record takes priority")
        self.assertEqual(self.store.draft(number)["state"], "working")

    def test_return_to_work_waits_for_a_new_record(self):
        number, self.results = self.add(), [result(), result()]
        self.write(number)
        old = self.check(number)
        self.assertTrue(self.store.return_to_work(number, old, "Change the date."))
        self.assertEqual(self.check(number), {})
        self.write(number)
        self.assertEqual(self.check(number)["state"], "passed")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("Change the date.", self.calls[1]["text"])

    def test_an_old_record_stays_inactive_after_two_change_requests(self):
        number, self.results = self.add(), [result(), result()]
        self.write(number)
        self.assertTrue(self.store.return_to_work(number, self.check(number), "Change the date."))
        self.assertTrue(verify.request_check(self.store, self.store.draft(number), self.now))
        manual = self.check(number)
        self.assertTrue(manual["manual"])
        self.assertTrue(self.store.return_to_work(number, manual, "Change the time."))
        self.assertEqual(self.check(number), {})
        self.assertEqual(len(self.calls), 2)

    def test_retry_uses_the_record_after_a_check_error(self):
        number = self.add()
        self.write(number)
        self.results = [claude_cli.ClaudeError("Stopped"), result()]
        self.assertEqual(self.check(number)["state"], "error")
        self.assertTrue(verify.request_check(self.store, self.store.draft(number), self.now))
        self.assertEqual(self.check(number)["commits"], 1)
        self.assertFalse(verify.request_check(self.store, self.store.draft(number), self.now))

    def test_a_good_work_passes_and_the_check_gets_no_words_of_the_author(self):
        number, self.results = self.add(), [result("met", "cannot tell")]
        self.assertEqual(self.check(number), {}, "the author did not finish")
        self.write(number, report="All is perfect.", answers=[{"question": "Which clock?", "answer": "The new one"}])
        found = self.check(number)
        self.assertEqual((found["state"], found["cost_usd"], found["session"]), ("passed", 0.32, self.calls[0]["session"]))
        self.assertEqual((found["commit"], found["commits"]), (repo.git(self.repo, "rev-parse", "HEAD"), 1))
        self.assertEqual([(item["text"], item["result"]) for item in found["items"]], list(zip(DONE_WHEN, ("met", "cannot tell"))))
        self.assertIn("1 of 2 requirements met, 1 not confirmed.", found["summary"])
        self.assertIn("Also seen: An old fault.", found["summary"])
        text = self.calls[0]["text"]
        for part in ("2. The date stays", "The new one", f"git diff {self.base}", "# Clock\n\nThe clock is late."):
            self.assertIn(part, text)
        for part in ("All is perfect", "Do task T-0001", "A rule."):
            self.assertNotIn(part, text)
        self.assertEqual((self.check(number), len(self.calls), self.told), (found, 1, []), "one work gets one check")

    def test_the_first_faults_go_to_the_author_and_the_second_ones_to_the_owner(self):
        number, bad = self.add(), result("not met", "met", ["The clock shows 25:00."])
        self.results, self.hears = [bad, bad, bad], False
        self.write(number)
        self.assertEqual((self.check(number)["state"], self.told), ("runs", []), "the author did not end its turn")
        self.hears = True
        self.check(number)
        self.assertEqual((self.check(number)["state"], len(self.told)), ("runs", 1), "the author gets the faults one time")
        self.assertIn("The clock shows 25:00.", self.told[0][1])
        self.assertIn("Not met: The clock is new (clock.py:1)", self.told[0][1])
        self.write(number, notes="The hour 25 is correct.")
        found = self.check(number)
        self.assertEqual((found["state"], len(self.told), self.calls[1]["work"]["notes"]), ("failed", 1, "The hour 25 is correct."))
        test_intake.git(self.repo, "commit", "-q", "--allow-empty", "-m", "third")
        self.write(number)  # The owner asked for a change, so this is new work.
        self.assertEqual((self.check(number)["state"], len(self.told)), ("runs", 2))

    def test_a_conclusion_without_a_commit_gets_a_check_that_doubts_it(self):
        number, self.results = self.add(), [result("met", "cannot tell"), result(faults=["The index has rows."])]
        head = repo.git(self.repo, "rev-parse", "HEAD")
        action = {"who": "Owner", "what": "Add credits", "seen": "No 429 in the log"}
        self.write(number, base=head, now="The provider has no quota.", waits=[action], proof=["fill.log:2"])
        found = self.check(number)
        self.assertEqual((found["state"], found["code"], found["commits"], found["waits"]), ("passed", False, 0, [action]))
        self.assertEqual(found["items"][0]["text"], "The provider has no quota.")
        self.assertIn("1 of 2 points confirmed, 1 not confirmed.", found["summary"])
        for part in ("Try to prove that its conclusion is wrong", "Add credits", "fill.log:2", "# Clock"):
            self.assertIn(part, self.calls[0]["text"])
        self.write(number, base=head, now="The provider has quota, but the index is empty.", waits=[])
        self.assertEqual((self.check(number)["state"], len(self.calls)), ("runs", 2), "a new conclusion gets a new check")
        self.check(number)
        self.assertIn("The index has rows.", self.told[0][1])
        self.write(number, base=head)
        self.assertIn('in the field "now"', self.check(number)["summary"])

    def test_a_push_needs_no_second_check_and_git_takes_the_button_away(self):
        number, self.results = self.add(), [result()]
        self.write(number, now="Committed.", waits=[])
        self.assertEqual(self.check(number)["commits"], 1)
        other = self.root / "origin.git"
        test_intake.git(self.root, "init", "-q", "--bare", str(other))
        test_intake.git(self.repo, "remote", "add", "origin", str(other))
        test_intake.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/work")
        self.assertEqual(self.check(number)["commits"], 1, "the bot does not ask git each second")
        self.now += verify.COUNT_SECONDS
        self.assertEqual(self.check(number)["commits"], 0)
        self.write(number, now="Pushed.", waits=["Deploy main"])
        found = self.check(number)
        self.assertEqual((found["now"], found["waits"], found["state"]), ("Pushed.", [{"who": "", "what": "Deploy main", "seen": ""}], "passed"))
        self.assertEqual(len(self.calls), 1, "the commit is the same")

    def test_new_words_about_the_same_commit_start_no_new_check(self):
        number, go = self.add(), threading.Event()
        self.addCleanup(go.set)
        self.results = [lambda: go.wait(20) and result(), result()]
        self.write(number, now="Committed.")
        self.checker.look()
        self.write(number, now="The owner looks at the page.", notes="The check still runs.")
        self.checker.look()
        self.assertEqual((self.state(number)["state"], self.state(number)["now"]), ("runs", "The owner looks at the page."))
        go.set()
        found = self.check(number)
        self.assertEqual((found["state"], found["now"], len(self.calls)), ("passed", "The owner looks at the page.", 1))
        self.write(number, now="The owner saw the page.", notes="The owner asked where the page is.")
        self.assertEqual((self.check(number)["state"], self.state(number)["now"], len(self.calls)), ("passed", "The owner saw the page.", 1))
        test_intake.git(self.repo, "commit", "-q", "--allow-empty", "-m", "third")
        self.write(number)
        self.check(number)
        self.assertEqual(len(self.calls), 2, "a new commit gets a check")

    def test_new_work_during_a_check_starts_a_new_check(self):
        number, go = self.add(), threading.Event()
        self.addCleanup(go.set)
        self.results = [lambda: go.wait(20) and result("not met"), result()]
        self.write(number)
        self.checker.look()
        test_intake.git(self.repo, "commit", "-q", "--allow-empty", "-m", "third")
        self.write(number)
        self.checker.look()
        go.set()
        self.assertEqual((self.check(number)["state"], len(self.calls), self.told), ("passed", 2, []), "the old result has no use")

    def test_an_action_in_a_strange_form_does_not_stop_the_task(self):
        self.assertEqual(verify._waits(None), [])
        self.assertEqual(verify._waits("Deploy"), [{"who": "", "what": "Deploy", "seen": ""}])
        self.assertEqual([one["what"] for one in verify._waits([{"who": "x"}, {"what": 5}, {"what": "y" * 9999}])], ["5", "y" * verify.LONGEST_WAIT])
        self.assertEqual(len(verify._waits(["x"] * 99)), verify.MOST_WAITS)

    def test_the_owner_gets_the_faults_when_the_author_does_nothing(self):
        number, self.results = self.add(), [result(good=False)]
        self.write(number)
        self.check(number)
        self.now += verify.REPAIR_SECONDS + 1
        found = self.check(number)
        self.assertEqual((found["state"], "back" in found), ("failed", False))

    def test_a_wrong_file_goes_back_to_the_author(self):
        other = self.root / "other"
        other.mkdir()
        test_intake.git(other, "init", "-q")
        for fields in ({"folder": str(other)}, {"folder": "src"}, {"folder": str(self.root / "none")}, {"base": "--output=x"}, {"base": "abcdef1"}):
            number = self.add()
            self.write(number, **fields)
            self.check(number)
            self.check(number)
            self.assertEqual(([entry[0] for entry in self.told], self.calls), ([number], []), fields)
            self.told.clear()
        number = self.add()
        path = verify.work_file(self.checker.folder(self.store.draft(number)))
        path.write_text("{", encoding="utf-8")
        self.assertIn("not correct JSON", self.check(number)["summary"])

    def test_an_error_is_not_silent_and_a_limit_starts_the_check_again(self):
        number = self.add()
        self.results = [claude_cli.LimitError("limit", 2000.0), result(), ValueError("x"), claude_cli.ClaudeError("It broke.")]
        self.write(number)
        found = self.check(number)
        self.assertEqual((found["state"], found["again"]), ("error", 2000.0))
        self.check(number)
        self.assertEqual(len(self.calls), 1)
        self.now = 2001.0
        self.assertEqual((self.check(number)["state"], "again" in self.state(number)), ("passed", False))
        first, second = self.calls
        self.assertEqual((first["session"], second["again"], second["text"]), (second["session"], True, verify.CONTINUE))
        for text in ("Not checked. ValueError: x", "Not checked. It broke."):
            test_intake.git(self.repo, "commit", "-q", "--allow-empty", "-m", text)
            self.write(number)
            found = self.check(number)
            self.assertEqual((found["state"], found["summary"]), ("error", text))

    def test_one_check_runs_at_a_time_and_a_new_start_of_the_bot_continues(self):
        first, second, go = self.add(), self.add(), threading.Event()
        self.addCleanup(go.set)
        self.results = [lambda: go.wait(20) and result(), result(), result()]
        self.write(first)
        self.write(second)
        self.checker.look()
        self.checker.look()
        self.assertEqual((self.checker._job[0], self.state(second)["summary"]), (first, "The check waits."))
        self.assertEqual(self.state(first)["until"] - self.state(first)["at"], verify.LIMIT_SECONDS)
        self.assertNotIn("until", self.state(second))
        self.store.decide(first, "done")
        self.checker.look()
        self.assertEqual(self.checker._job[0], second, "a closed task does not hold the next one")
        go.set()
        self.assertEqual((self.check(second)["state"], self.state(first)["state"]), ("passed", "runs"))
        number = self.add()
        self.store.set_verify(number, {"state": "runs", "work": self.written + 10, "returns": 0, "at": 1.0, "items": [], "summary": ""})
        self.write(number)
        self.assertEqual(self.check(number)["state"], "passed", "the bot stopped during this check")

    def test_the_owner_sees_that_the_files_changed_during_the_check(self):
        def ends_of_lines():
            (self.repo / "src" / "clock.py").write_bytes(b"a = 2\r\n")
            return result()

        def change():
            (self.repo / "src" / "clock.py").write_text("a = 3\n")
            return result()
        repo.git(self.repo, "config", "core.autocrlf", "true")
        number, self.results = self.add(), [ends_of_lines, change]
        self.write(number)
        self.assertNotIn("changed during the check", self.check(number)["summary"], "a built file with other ends of lines")
        test_intake.git(self.repo, "commit", "-q", "--allow-empty", "-m", "third")
        self.write(number)
        self.assertIn("changed during the check", self.check(number)["summary"])

    def test_the_model_does_not_decide_the_state(self):
        for answer, state in ((result(), "passed"), (result("cannot tell"), "passed"), (result("not met"), "failed"),
                              (result(faults=["x"]), "failed"), (result(good=False), "failed")):
            self.assertEqual(verify.judge(DONE_WHEN, answer)["state"], state)
        missing = verify.judge([*DONE_WHEN, "Third"], result())
        self.assertEqual(missing["items"][2]["result"], "cannot tell")
        self.assertIn("2 of 3 requirements met, 1 not confirmed.", missing["summary"])


class BotCheckTests(test_intake.BotBase):
    def test_the_bot_checks_a_finished_work_and_gives_the_faults_to_the_author(self):
        self.now, path = time.time(), self.make_repo()
        self.configs = [pipeline.Config(path, "main", name="web")]
        self.bot, told = self.make_bot(), []
        body = {"title": "Clock", "what": "Late", "repo": "web", "done_when": DONE_WHEN, "questions": [], "missing": []}
        [number] = self.store.add_batch([], "c", [], [], [], [(body, ["q"])])
        self.store.start_work(number, "author", "small")
        folder = self.store.folder / "tasks" / "T-0001"
        folder.mkdir(parents=True)
        (folder / "task.md").write_text("Do it.\n\n# Clock", encoding="utf-8")
        verify.work_file(folder).write_text(json.dumps({"folder": str(path), "base": repo.git(path, "rev-parse", "HEAD"), "now": "No quota."}), encoding="utf-8")
        with mock.patch.object(verify, "LOOK_SECONDS", 0.05), \
                mock.patch.object(sessions, "to_session", lambda store, number, text: not told.append((number, text))), \
                mock.patch.object(verify.Checker, "_session", lambda *_: (result("not met"), {"cost_usd": 1})):
            end = time.time() + 20
            self.run_until(lambda: told or time.time() > end)
        self.assertEqual(len(told), 1)
        self.assertIn("Not met: No quota.", told[0][1])


FAKE = """import json, sys, time
print(json.dumps({"type": "system", "subtype": "hook_response", "output": "x" * 200000}), flush=True)  # Before it reads.
text = sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "permissionMode": sys.argv[1]}, separators=(",", ":")), flush=True)
print(json.dumps({"type": "user", "message": "SECRET"}, separators=(",", ":")), flush=True)
if sys.argv[2] == "late":
    time.sleep(60)
print(json.dumps({"type": "result", "total_cost_usd": 1, "structured_output": {"asked": "You check" in text}}, separators=(",", ":")))
"""


class SessionTests(CheckBase):
    """The program of the session, with a small program in place of Claude Code."""

    def run_program(self, mode="auto", kind="good"):
        number = self.add()
        self.write(number)
        row = self.store.draft(number)
        work = verify.read_work(verify.work_file(self.checker.folder(row)), self.repo)
        with mock.patch.object(verify, "command", return_value=[sys.executable, "-c", FAKE, mode, kind]):
            return self.checker._session(row, work, verify.prompt(row, work, "# Clock" + "x" * 200000), "s", False)

    def test_the_session_returns_its_result(self):
        found, stats = self.run_program()
        self.assertEqual((found, stats["cost_usd"]), ({"asked": True}, 1))

    def test_a_session_without_auto_mode_or_without_an_end_stops(self):
        with self.assertRaisesRegex(claude_cli.ClaudeError, "needs the mode auto"):
            self.run_program(mode="default", kind="late")
        with mock.patch.object(verify, "LIMIT_SECONDS", 1), self.assertRaisesRegex(claude_cli.ClaudeError, "did not end"):
            self.run_program(kind="late")

    def test_the_command_cannot_push_and_reaches_no_connector(self):
        with mock.patch.object(claude_cli, "find_claude", return_value="claude"):
            line = verify.command("s", Path("servers.json"), "Read(//x/**)")
            manual = verify.command("s", None, "Read(//x/**)", manual=True)
        self.assertEqual(manual[manual.index("--tools") + 1], "Read,Glob,Grep")
        self.assertNotIn("--mcp-config", manual)
        self.assertIn("Bash(git push *)", line[line.index("--disallowedTools") + 1])
        self.assertIn("--strict-mcp-config", line)
        self.assertEqual(line[line.index("--permission-mode") + 1], "auto")


if __name__ == "__main__":
    unittest.main()
