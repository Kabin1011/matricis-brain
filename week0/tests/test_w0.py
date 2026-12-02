"""Tests for the week 0 tools. Run: python -m unittest discover -s week0/tests"""
import csv
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
W0 = ROOT / "w0.py"
sys.path.insert(0, str(ROOT))


def run_hook(home: str, tool: str, payload, extra_env=None) -> subprocess.CompletedProcess:
    env = dict(os.environ, MATRICIS_W0_HOME=home, **(extra_env or {}))
    data = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, str(W0), "hook", tool], input=data.encode("utf-8"),
                          capture_output=True, env=env, timeout=30)


def events(home: str) -> list[dict]:
    path = Path(home) / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / "services" / "auth").mkdir(parents=True)
    (repo / "web" / "pages").mkdir(parents=True)
    (repo / "services" / "auth" / "token.py").write_text("def refresh_login_token():\n    pass\n")
    (repo / "services" / "auth" / "store.py").write_text("class SessionStore:\n    pass\n")
    (repo / "services" / "auth" / "util.py").write_text("import services.auth.token\n")
    (repo / "web" / "pages" / "a.ts").write_text("import { x } from './b'\nexport function renderInvoice() {}\n")
    (repo / "web" / "pages" / "b.ts").write_text("export const x = 1\n")
    (repo / "web" / "pages" / "c.ts").write_text("import '../lib/money'\n")
    (repo / "web" / "lib").mkdir()
    (repo / "web" / "lib" / "money.ts").write_text("export function roundInvoicePrice() {}\n")
    (repo / "web" / "lib" / "fmt.ts").write_text("export const formatter = 1\n")
    (repo / "web" / "lib" / "z.ts").write_text("export const zeta = 1\n")
    git(repo.parent, "init", "-q", str(repo))
    git(repo, "add", ".")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return repo


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_fail_open_on_bad_input(self):
        result = run_hook(self.home, "claude_code", "not json")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(len(events(self.home)), 1)

    def test_fail_open_when_data_folder_is_unusable(self):
        bad = os.path.join(self.home, "file")
        Path(bad).write_text("x")
        result = run_hook(bad, "claude_code", {"hook_event_name": "Stop"})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def test_edit_path_and_no_prompt_text(self):
        run_hook(self.home, "claude_code", {
            "hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": self.home,
            "prompt": "I already told you to use pnpm. Secret sk-abc."})
        run_hook(self.home, "claude_code", {
            "hook_event_name": "PreToolUse", "session_id": "s1", "cwd": self.home,
            "tool_name": "Edit", "tool_input": {"file_path": "src\\a.py", "old_string": "x", "new_string": "y"}})
        text = (Path(self.home) / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("pnpm", text)
        self.assertNotIn("sk-abc", text)
        rows = events(self.home)
        self.assertEqual(rows[0]["corr"], ["en_told"])
        self.assertTrue(rows[1]["paths"][0].endswith("/src/a.py"))
        self.assertEqual(rows[1]["sid"], "claude_code:s1")

    def test_vietnamese_correction(self):
        run_hook(self.home, "claude_code", {"hook_event_name": "UserPromptSubmit", "session_id": "s",
                                            "prompt": "Tôi đã nói rồi, nhắc lại lần nữa"})
        self.assertEqual(set(events(self.home)[0]["corr"]), {"vi_told", "vi_repeat"})

    def test_codex_apply_patch_paths(self):
        patch = "*** Begin Patch\n*** Update File: lib/x.rs\n@@\n-a\n+b\n*** Add File: lib/y.rs\n+c\n*** End Patch"
        run_hook(self.home, "codex", {"hook_event_name": "PreToolUse", "session_id": "c1", "cwd": self.home,
                                      "tool_name": "apply_patch", "tool_input": {"command": patch}})
        paths = events(self.home)[0]["paths"]
        self.assertEqual(len(paths), 2)
        self.assertTrue(paths[0].endswith("lib/x.rs"))

    def test_bash_write_detected_by_git_snapshot(self):
        repo = make_repo(Path(self.home))
        base = {"session_id": "b1", "cwd": str(repo), "tool_name": "Bash", "tool_use_id": "t1",
                "tool_input": {"command": "echo hi > web/lib/z.ts"}}
        run_hook(self.home, "claude_code", dict(base, hook_event_name="PreToolUse"))
        time.sleep(0.05)
        (repo / "web" / "lib" / "z.ts").write_text("changed\n")
        run_hook(self.home, "claude_code", dict(base, hook_event_name="PostToolUse"))
        rows = events(self.home)
        self.assertTrue(rows[0]["write_hint"])
        self.assertEqual(rows[0]["cmd_head"], "echo")
        self.assertTrue(rows[1]["bash_changed"][0].endswith("web/lib/z.ts"))

    def test_spy_records_payload(self):
        from matricis_w0 import common  # noqa: F401
        env_home = self.home
        subprocess.run([sys.executable, str(W0), "spy", "on", "--hours", "1"],
                       env=dict(os.environ, MATRICIS_W0_HOME=env_home), check=True, capture_output=True)
        run_hook(self.home, "codex", {"hook_event_name": "SessionStart", "session_id": "x"})
        self.assertTrue((Path(self.home) / "payloads.jsonl").exists())


class AnalyzeTests(unittest.TestCase):
    def test_same_file_overlap_and_verdict(self):
        with tempfile.TemporaryDirectory() as home:
            os.environ["MATRICIS_W0_HOME"] = home
            try:
                from matricis_w0 import analyze
                for sid, tool in (("a", "claude_code"), ("b", "codex")):
                    run_hook(home, tool, {"hook_event_name": "PostToolUse", "session_id": sid, "cwd": home,
                                          "tool_name": "Edit", "tool_input": {"file_path": "x/y/z.py"}})
                run_hook(home, "codex", {"hook_event_name": "PostToolUse", "session_id": "b", "cwd": home,
                                         "tool_name": "Edit", "tool_input": {"file_path": "x/y/other.py"}})
                report = analyze.run(14)
                self.assertIn("INSUFFICIENT_DATA", report)
                with open(Path(home) / "incidents-auto.csv", encoding="utf-8-sig") as handle:
                    rows = list(csv.DictReader(handle))
                cats = sorted(row["category"] for row in rows)
                self.assertIn("OVERLAP_SAME_FILE", cats)
                self.assertIn("OVERLAP_SAME_INTENT", cats)
                # the owner confirms one row; a second run keeps the confirmation.
                rows[0]["confirmed"] = "Y"
                with open(Path(home) / "incidents-auto.csv", "w", encoding="utf-8-sig", newline="") as handle:
                    writer = csv.DictWriter(handle, fieldnames=analyze.AUTO_FIELDS)
                    writer.writeheader()
                    writer.writerows(rows)
                analyze.run(14)
                with open(Path(home) / "incidents-auto.csv", encoding="utf-8-sig") as handle:
                    again = {row["id"]: row for row in csv.DictReader(handle)}
                self.assertEqual(again[rows[0]["id"]]["confirmed"], "Y")
            finally:
                os.environ.pop("MATRICIS_W0_HOME", None)

    def test_verdict_rule(self):
        from matricis_w0.analyze import verdict
        self.assertTrue(verdict({"OVERLAP_SAME_FILE": 1}, 14).startswith("STOP"))
        self.assertTrue(verdict({"OVERLAP_SAME_FILE": 2}, 14).startswith("CONTINUE"))
        self.assertTrue(verdict({"FORGOT_RULE": 9}, 14).startswith("STOP"))


class InstallTests(unittest.TestCase):
    def test_idempotent_and_keeps_other_hooks(self):
        from matricis_w0 import install
        with tempfile.TemporaryDirectory() as home:
            settings = Path(home) / ".claude" / "settings.json"
            settings.parent.mkdir()
            other = {"type": "command", "command": "echo mine"}
            settings.write_text(json.dumps({"model": "opus", "hooks": {"Stop": [{"hooks": [other]}]}}))
            install.run(["claude", "codex"], remove=False, dry_run=False, home=Path(home))
            install.run(["claude", "codex"], remove=False, dry_run=False, home=Path(home))
            data = json.loads(settings.read_text())
            self.assertEqual(data["model"], "opus")
            stop_commands = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
            self.assertEqual(stop_commands.count("echo mine"), 1)
            self.assertEqual(sum(install.MARKER in c for c in stop_commands), 1)
            codex = json.loads((Path(home) / ".codex" / "hooks.json").read_text())
            self.assertEqual(codex["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"], 3)
            install.run(["claude", "codex"], remove=True, dry_run=False, home=Path(home))
            data = json.loads(settings.read_text())
            self.assertEqual(data["hooks"], {"Stop": [{"hooks": [other]}]})
            self.assertNotIn("hooks", json.loads((Path(home) / ".codex" / "hooks.json").read_text()))
            self.assertTrue(list(settings.parent.glob("settings.json.matricis-bak-*")))


class RoutingTests(unittest.TestCase):
    def test_units_draft_and_eval(self):
        with tempfile.TemporaryDirectory() as home:
            os.environ["MATRICIS_W0_HOME"] = home
            try:
                from matricis_w0 import routing
                repo = make_repo(Path(home))
                units = routing.find_units(routing.tracked_files(str(repo)))
                self.assertIn("services/auth", units)
                self.assertIn("web/lib", units)
                path = routing.draft([str(repo)])
                with open(path, encoding="utf-8-sig") as handle:
                    rows = list(csv.DictReader(handle))
                direct = [r for r in rows if r["category"] == "DIRECT"]
                self.assertTrue(direct)
                dependency = [r for r in rows if r["category"] == "DEPENDENCY"]
                self.assertTrue(any(r["correct_subfolders"] == "web/pages" for r in dependency))
                questions = Path(home) / "q.csv"
                with open(questions, "w", encoding="utf-8", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(["id", "repo", "question", "correct_subfolders", "category", "status"])
                    writer.writerow(["Q1", "repo", "where is the auth token refreshed", "services/auth", "DIRECT", "APPROVED"])
                    writer.writerow(["Q2", "repo", "change rounding of invoice", "web/lib", "INDIRECT", "APPROVED"])
                result = routing.evaluate(str(questions), [str(repo)])
                self.assertIn("recall@5 = 0.50", result)
            finally:
                os.environ.pop("MATRICIS_W0_HOME", None)


class BaselineTests(unittest.TestCase):
    def test_claude_and_codex_parsing(self):
        import datetime as dt
        from matricis_w0 import baseline
        with tempfile.TemporaryDirectory() as home:
            proj = Path(home) / "claude" / "p1"
            proj.mkdir(parents=True)
            usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100,
                     "cache_creation_input_tokens": 20}
            lines = [
                {"type": "user", "cwd": "C:\\r", "timestamp": "2026-12-01T10:00:00Z"},
                {"type": "assistant", "timestamp": "2026-12-01T10:00:01Z",
                 "message": {"id": "m1", "model": "m", "usage": usage,
                             "content": [{"type": "tool_use", "name": "Read", "input": {}}]}},
                {"type": "assistant", "timestamp": "2026-12-01T10:00:02Z",
                 "message": {"id": "m1", "model": "m", "usage": usage,
                             "content": [{"type": "tool_use", "name": "Edit", "input": {}}]}},
            ]
            (proj / "s1.jsonl").write_text("\n".join(json.dumps(x) for x in lines))
            rows = baseline.claude_sessions(Path(home) / "claude", dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc))
            row = rows["s1"]
            self.assertEqual((row["input_uncached"], row["cache_read"], row["tool_calls"]), (10, 100, 2))
            self.assertEqual(row["calls_before_first_edit"], 1)
            cdir = Path(home) / "codex"
            cdir.mkdir()
            clines = [
                {"type": "session_meta", "timestamp": "2026-12-01T10:00:00Z", "payload": {"id": "c1", "cwd": "C:\\r"}},
                {"type": "response_item", "timestamp": "2026-12-01T10:00:01Z",
                 "payload": {"type": "custom_tool_call", "name": "exec", "input": "apply_patch(...)"}},
                {"type": "event_msg", "timestamp": "2026-12-01T10:00:02Z", "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 50}}}},
            ]
            (cdir / "rollout-x.jsonl").write_text("\n".join(json.dumps(x) for x in clines))
            crow = baseline.codex_sessions(cdir, dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc))["c1"]
            self.assertEqual((crow["input_uncached"], crow["cache_read"], crow["edits"]), (100, 900, 1))


if __name__ == "__main__":
    unittest.main()
