"""Tests for the intake prototype. Run: python -m unittest discover -s proto/intake/tests

The chat text in these tests is invented. Never put a real chat in this repository.
"""
import contextlib
import datetime
import html
import io
import json
import os
import queue
import socket
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unicodedata
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

INTAKE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INTAKE))

import agents  # noqa: E402
import browser  # noqa: E402
import cards  # noqa: E402
import claude_cli  # noqa: E402
import codex_cli  # noqa: E402
import discover  # noqa: E402
import english  # noqa: E402
import forms  # noqa: E402
import intake  # noqa: E402
import model  # noqa: E402
import pipeline  # noqa: E402
import repeats  # noqa: E402
import repo  # noqa: E402
import rpi  # noqa: E402
import telegram  # noqa: E402
from store import Store  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\nfake"
OWNER = 42


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def message(number, text, **extra):
    return {"id": f"m{number}", "sender": "requester", "text": text, "picture": "", "cut": False, **extra}


def draft(title="Fix the clock", evidence=("m1",), **extra):
    return {"title": title, "type": "bug", "what": "The clock is late.", "why": "Not stated.",
            "done_when": ["The clock is correct."], "evidence": list(evidence), "assumptions": [],
            "questions": [{"text": "Cái đồng hồ nào vậy anh?", "blocking": True}], **extra}


def extraction():
    return {"messages": [message(1, "đồng hồ bị trễ"), message(2, "nhánh feat/new-clock tới đâu rồi")],
            "drafts": [draft(), draft("Report the state of the branch", ("m2",))]}


def grounding(*indexes, path="src/clock.py", line=2):
    return {"drafts": [{"index": index, "title": "Fix the clock", "type": "bug", "size": "S", "what": "The clock is late.",
                        "why": "Not stated.", "findings": ["src/clock.py adds one hour."],
                        "where": [{"path": path, "line": line, "reason": "It adds the offset."}],
                        "done_when": ["The clock is correct."], "assumptions": [], "questions": []}
                       for index in indexes]}


BUG_FORM = """[BÁO LỖI]
Tóm tắt: Đồng hồ bị trễ
Lúc xảy ra: 2026-12-23 08:55 (UTC+07:00)
Trang hoặc link: https://example.com/clock
Môi trường: Bản chính thức
Các bước đã làm: Mở trang
  Bấm Lưu
  Ghi chú: bấm hai lần
Kết quả nhìn thấy: Giờ cũ
Kết quả mong đợi: Giờ mới
Tần suất: Lần nào cũng bị
Mức độ: Lỗi nhỏ"""


def in_quotes(text):
    """Stand in for a translation: a line that is not in English becomes a quote."""
    return "\n".join(f'"{line}"' if english.is_foreign(line) else line for line in text.splitlines())


class FakeClaude:
    """It gives prepared results and records the calls."""

    def __init__(self, *results):
        self.results, self.calls, self.review = list(results), [], []
        self.same, self.compared = [], []
        self.verdicts, self.verified, self.watch = [], [], lambda: None
        self.wrote, self.write_english, self.unclear = [], in_quotes, []

    def work(self, scope):
        return contextlib.nullcontext()

    def once(self, name, make):
        return make()

    def has_results(self):
        return False

    def __call__(self, system, text, pictures, schema, *, step, folder=None, write=False, timeout=0, not_by=(), reach=None):
        self.watch()
        if schema is repeats.SCHEMA:
            self.compared.append(json.loads(text))
            if isinstance(self.same, Exception):
                raise self.same
            return {"same": self.same}, {"cost_usd": 0.01}
        if schema is english.SCHEMA:
            self.wrote.append(json.loads(text)["texts"])
            return {"texts": [{"id": item["id"], "text": self.write_english(item["text"])} for item in self.wrote[-1]],
                    "unclear": self.unclear}, {"cost_usd": 0.01}
        if schema is rpi.VERIFY_SCHEMA:
            self.verified.append({"text": text, "not_by": not_by, "write": write})
            return self.verdicts.pop(0) if self.verdicts else {"requirements": [], "problems": []}, {"cost_usd": 0.01}
        if schema is rpi.REPORT_SCHEMA:
            self.reported = text
            return {"result": "It is done.", "proof": ["The test passes."], "look_at": [], "new_tasks": [],
                    "owner": {"result": "Xong.", "proof": ["Test đạt."], "look_at": [], "new_tasks": []}, "reply": "Anh ơi, đồng hồ đã đúng, chờ duyệt."}, {"cost_usd": 0.01}
        self.calls.append({"text": text, "pictures": pictures, "folder": folder, "write": write, "reach": reach})
        result = {"problems": self.review} if schema is rpi.REVIEW_SCHEMA else self.results.pop(0)
        if result is KeyboardInterrupt:
            raise KeyboardInterrupt
        if callable(result):
            result = result(folder)
        if isinstance(result, Exception):
            raise result
        if reach:  # The result comes with the list of the tool calls.
            return result[0], {"cost_usd": 0.01, "trace": result[1]}
        return result, {"cost_usd": 0.01}


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "data")
        self.addCleanup(self.store.close)

    def make_repo(self):
        path = self.root / "repo"
        (path / "src").mkdir(parents=True)
        (path / "src" / "clock.py").write_text("a = 1\nb = 2\n")
        git(self.root, "init", "-q", "-b", "main", "repo")
        git(path, "add", ".")
        git(path, "commit", "-qm", "first")
        return path


class ModelTests(unittest.TestCase):
    def test_message_that_no_draft_uses_gives_a_warning(self):
        result = extraction()
        result["drafts"].pop()
        self.assertIn("feat/new-clock", " ".join(model.check_extract(result)))

    def test_message_of_the_owner_gives_no_warning(self):
        result = {"messages": [message(1, "x"), message(2, "ok", sender="owner")], "drafts": [draft()]}
        self.assertEqual(model.check_extract(result), [])

    def test_draft_with_a_false_source_gives_a_warning(self):
        result = {"messages": [message(1, "x")], "drafts": [draft(evidence=("m1", "m9")), draft(evidence=("m7",))]}
        warnings = model.check_extract(result)
        self.assertEqual(result["drafts"][0]["evidence"], ["m1"])
        self.assertEqual(warnings, ["Draft 2 cites no message that exists."])

    def test_cut_message_gives_a_warning(self):
        result = {"messages": [message(1, "the te", cut=True)], "drafts": [draft()]}
        self.assertIn("cut in the picture", model.check_extract(result)[0])

    def test_path_that_does_not_exist_goes_out(self):
        merged = model.merge_ground([draft()], grounding(0, path="src/ghost.py"), lambda path: None)[0]
        self.assertEqual(merged["where"], [])
        self.assertEqual(merged["warnings"], ["This path does not exist: src/ghost.py"])

    def test_line_after_the_end_of_the_file_goes_out(self):
        merged = model.merge_ground([draft()], grounding(0, line=99), lambda path: 2)[0]
        self.assertEqual(merged["where"][0]["line"], 0)

    def test_missing_draft_in_the_code_step_stays(self):
        merged = model.merge_ground([draft(), draft("Second")], grounding(0), lambda path: 2)
        self.assertEqual(merged[1]["title"], "Second")
        self.assertIn("no result", merged[1]["warnings"][0])


class FormTests(unittest.TestCase):
    def test_full_form(self):
        found, rest = forms.parse("anh gửi nè\n" + BUG_FORM)
        self.assertEqual((len(found), rest, forms.missing(found[0])), (1, "anh gửi nè", []))
        values = found[0]["values"]
        self.assertEqual(values["place"], "https://example.com/clock")
        # An indented line is not a label. The page writes the lines in this way.
        self.assertEqual(values["steps"], "Mở trang\nBấm Lưu\nGhi chú: bấm hai lần")
        self.assertNotIn("notes", values)

    def test_blank_form_is_not_a_request(self):
        for kind in forms.FIELDS:
            self.assertEqual(forms.parse(forms.blank(kind)), ([], ""))

    def test_each_label_of_the_blank_form_is_read(self):
        for kind, fields in forms.FIELDS.items():
            text = "\n".join(line + " x" if line.endswith(":") else line for line in forms.blank(kind).splitlines())
            self.assertEqual(set(forms.parse(text)[0][0]["values"]), {field.key for field in fields})

    def test_empty_field_stays_empty(self):
        form = forms.parse(BUG_FORM.replace("Giờ cũ", "-"))[0][0]
        self.assertEqual([field.key for field in forms.missing(form)], ["actual"])
        self.assertEqual(forms.draft(form, "f1")["missing"], ["Kết quả nhìn thấy"])

    def test_two_forms_and_decomposed_letters(self):
        text = unicodedata.normalize("NFD", BUG_FORM + "\n\nđề xuất thay đổi\nTóm tắt: Thêm nút")
        self.assertEqual([form["kind"] for form in forms.parse(text)[0]], ["bug", "change"])

    def test_page_has_the_fields(self):
        page = forms.page()
        self.assertNotIn("/*FORMS*/null", page)
        for fields in forms.FIELDS.values():
            for field in fields:
                self.assertIn(field.label, page)


class ClaudeTests(unittest.TestCase):
    def test_picture_goes_in_the_message(self):
        content = json.loads(claude_cli.user_message("hi", [PNG]))["message"]["content"]
        self.assertEqual(content[0]["source"]["media_type"], "image/png")
        self.assertEqual(content[1], {"type": "text", "text": "hi"})

    def test_unknown_picture_is_an_error(self):
        with self.assertRaises(claude_cli.ClaudeError):
            claude_cli.user_message("hi", [b"MZ"])

    def test_call_never_gets_a_tool_that_writes(self):
        for tools in ("", claude_cli.READ_TOOLS):
            line = claude_cli.command("claude", "sonnet", "f", {}, tools)
            self.assertIn("--restricted", line)
            self.assertEqual(line[line.index("--tools") + 1], tools)
        self.assertIn("acceptEdits", claude_cli.command("claude", "sonnet", "f", {}, claude_cli.WRITE_TOOLS))
        self.assertNotIn("Bash", claude_cli.WRITE_TOOLS)
        self.assertFalse({"Bash", "Write", "Edit", "WebFetch"} & set(claude_cli.READ_TOOLS.split(",")))

    def test_npm_batch_file_gives_the_native_program(self):
        with tempfile.TemporaryDirectory() as temp:
            batch = Path(temp, "claude.cmd")
            with mock.patch("shutil.which", return_value=str(batch)):
                with self.assertRaises(claude_cli.ClaudeError):
                    claude_cli.find_claude()
                native = Path(temp, "node_modules", "@anthropic-ai", "claude-code", "bin", "claude.exe")
                native.parent.mkdir(parents=True)
                native.touch()
                self.assertEqual(claude_cli.find_claude(), str(native))

    def test_parse_reads_the_result_line(self):
        output = '{"type":"system"}\nnoise\n{"type":"result","structured_output":{"a":1},"total_cost_usd":0.5}\n'
        result, stats = claude_cli.parse(output)
        self.assertEqual((result, stats["cost_usd"]), ({"a": 1}, 0.5))

    def test_parse_reports_an_error(self):
        for output in ("", '{"type":"result","is_error":true,"result":"limit"}', '{"type":"result","result":"text"}'):
            with self.assertRaises(claude_cli.ClaudeError):
                claude_cli.parse(output)


class RepoTests(Base):
    def test_export_reads_the_commit_and_not_the_working_tree(self):
        path = self.make_repo()
        (path / "src" / "clock.py").write_text("dirty")
        commit, folder = repo.export(path, "main", self.root / "cache")
        self.assertEqual((folder / "src" / "clock.py").read_text(), "a = 1\nb = 2\n")
        self.assertEqual(repo.export(path, "main", self.root / "cache"), (commit, folder))
        self.assertEqual((path / "src" / "clock.py").read_text(), "dirty")

    def test_export_without_build_output(self):
        path = self.make_repo()
        (path / "out").mkdir()
        (path / "out" / "bundle.js").write_text("x")
        git(path, "add", ".")
        git(path, "commit", "-qm", "build")
        _, full = repo.export(path, "main", self.root / "cache")
        _, folder = repo.export(path, "main", self.root / "cache", ("out",))
        self.assertTrue((full / "out" / "bundle.js").exists())
        self.assertFalse((folder / "out").exists())
        self.assertTrue((folder / "src" / "clock.py").exists())

    def test_ref_cannot_be_an_option(self):
        with self.assertRaises(repo.RepoError):
            repo.export(self.make_repo(), "--output=x", self.root / "cache")

    def test_branch_facts_from_the_remote(self):
        path = self.make_repo()
        git(path, "branch", "feat/new-clock")
        git(self.root, "clone", "-q", "repo", "clone")
        facts = repo.branch_facts(self.root / "clone", "xem feat/new-clock, feat/old-clock với src/clock.py nhé")
        self.assertEqual(len(facts), 2)
        self.assertRegex(facts["feat/new-clock"], r"exists at \w{8} \(the remote")
        self.assertIn("does not exist", facts["feat/old-clock"])

    def test_branch_facts_without_a_remote(self):
        self.assertIn("remote was not reachable", repo.branch_facts(self.make_repo(), "feat/x")["feat/x"])

    def test_line_counter_stays_in_the_folder(self):
        count = repo.line_counter(self.make_repo())
        self.assertEqual(count("src/clock.py"), 2)
        self.assertIsNone(count("../data/intake.db"))


class PipelineTests(Base):
    def test_full_run_with_code(self):
        self.store.add_item("", PNG)
        self.store.add_item("đồng hồ bị trễ", None)
        ask = FakeClaude(extraction(), grounding(0, 1))
        numbers, warnings = pipeline.run(self.store, pipeline.Config(self.make_repo(), "main"), ask)
        self.assertEqual((len(numbers), warnings), (2, []))
        self.assertEqual(self.store.waiting(), [])
        self.assertIsNone(ask.calls[0]["folder"])
        self.assertEqual(ask.calls[0]["pictures"], [PNG])
        self.assertIn("feat/new-clock does not exist", ask.calls[1]["text"])
        self.assertIn("does not exist", self.store.draft(numbers[1])["draft"]["findings"][0])
        row = self.store.draft(numbers[0])
        self.assertEqual(row["draft"]["findings"], ["src/clock.py adds one hour."])
        self.assertEqual((row["quotes"], row["draft"]["size"]), (["đồng hồ bị trễ"], "S"))

    def test_note_on_a_picture_is_not_chat_text_and_gets_an_answer(self):
        self.store.add_item("do only the first one", PNG)
        self.store.add_item("đồng hồ bị trễ", None)
        ask = FakeClaude(extraction())
        _, warnings = pipeline.run(self.store, pipeline.Config(), ask)
        notes, chat = ask.calls[0]["text"].split("Text that the owner copied")
        self.assertIn("do only the first one", notes)
        self.assertIn("đồng hồ bị trễ", chat)
        self.assertNotIn("do only the first one", chat)
        self.assertIn("It starts no work", warnings[0])

    def test_form_needs_no_model(self):
        self.store.add_item("", PNG)
        self.store.add_item(BUG_FORM, None)
        ask = FakeClaude()
        numbers, warnings = pipeline.run(self.store, pipeline.Config(self.make_repo(), "main"), ask)
        self.assertEqual((ask.calls, len(numbers), warnings), ([], 1, []))
        row = self.store.draft(numbers[0])["draft"]
        self.assertEqual((row["title"], row["done_when"], row["pictures"]), ("Đồng hồ bị trễ", ["Giờ mới"], [1]))
        self.assertIn("Lúc xảy ra: 2026-12-23 08:55", row["what"])

    def test_form_with_an_empty_field_waits_for_the_answer(self):
        self.store.add_item(BUG_FORM.replace("Giờ cũ", ""), PNG)
        config, ask = pipeline.Config(self.make_repo(), "main"), FakeClaude()
        numbers, _ = pipeline.run(self.store, config, ask)
        self.assertIsNone(pipeline.approve(self.store, numbers[0]))
        self.assertIsNone(rpi.make_plan(self.store, config, numbers[0], ask))
        self.assertEqual(pipeline.questions(self.store, 1), ["Kết quả nhìn thấy:"])
        with self.assertRaisesRegex(forms.FormError, "Kết quả nhìn thấy"):
            pipeline.revise(self.store, config, numbers[0], "ok", ask)
        new = pipeline.revise(self.store, config, numbers[0], "Kết quả nhìn thấy: Giờ cũ", ask)
        self.assertIn("Kết quả nhìn thấy: Giờ cũ", self.store.draft(new)["quotes"][0])
        noted = pipeline.revise(self.store, config, new, "chỉ sửa trên mobile", ask)
        self.assertEqual(self.store.draft(noted)["draft"]["notes"], ["chỉ sửa trên mobile"])
        self.assertEqual((ask.calls, pipeline.approve(self.store, noted).is_file()), ([], True))

    def test_form_and_informal_chat_together(self):
        self.store.add_item(BUG_FORM, None)
        self.store.add_item("nhánh mới tới đâu rồi", None)
        ask = FakeClaude({"messages": [message(1, "nhánh mới tới đâu rồi")], "drafts": [draft()]})
        numbers, _ = pipeline.run(self.store, pipeline.Config(), ask)
        self.assertNotIn("BÁO LỖI", ask.calls[0]["text"])
        self.assertEqual([self.store.draft(number)["draft"]["evidence"] for number in numbers], [["m1"], ["f1"]])

    def test_messages_stay_when_a_step_fails(self):
        self.store.add_item("x", None)
        config = pipeline.Config(self.make_repo(), "main")
        for results in ([claude_cli.ClaudeError("limit")], [extraction(), claude_cli.ClaudeError("limit")]):
            with self.assertRaises(claude_cli.ClaudeError):
                pipeline.run(self.store, config, FakeClaude(*results))
            self.assertEqual((len(self.store.waiting()), self.store.drafts()), (1, []))

    def test_approve_writes_the_task_one_time(self):
        self.store.add_item("x", None)
        numbers, _ = pipeline.run(self.store, pipeline.Config(), FakeClaude(extraction()))
        path = pipeline.approve(self.store, numbers[0])
        text = path.read_text(encoding="utf-8")
        self.assertIn("State: approved.", text)
        self.assertIn("> đồng hồ bị trễ", text)
        self.assertIsNone(pipeline.approve(self.store, numbers[0]))
        self.assertIsNone(pipeline.approve(self.store, 99))

    def test_revise_closes_the_old_version(self):
        self.store.add_item("x", None)
        config = pipeline.Config(self.make_repo(), "main")
        numbers, _ = pipeline.run(self.store, config, FakeClaude(extraction(), grounding(0, 1)))
        ask = FakeClaude(grounding(0))
        new = pipeline.revise(self.store, config, numbers[0], "chỉ sửa trên mobile", ask)
        self.assertIn("chỉ sửa trên mobile", ask.calls[0]["text"])
        self.assertEqual(self.store.draft(numbers[0])["state"], "replaced")
        self.assertEqual(self.store.draft(new)["quotes"], ["đồng hồ bị trễ"])
        self.assertIsNone(pipeline.approve(self.store, numbers[0]))

    def test_questions_skip_rejected_drafts(self):
        self.store.add_item("x", None)
        numbers, _ = pipeline.run(self.store, pipeline.Config(), FakeClaude(extraction()))
        self.store.decide(numbers[0], "rejected")
        self.assertEqual(len(pipeline.questions(self.store, 1)), 1)


def research(path="src/clock.py"):
    return {"summary": "The clock adds one.", "flow": [{"path": path, "line": 1, "fact": "It adds one."}],
            "causes": [{"cause": "One hour too much.", "state": "possible", "evidence": "Line 1.", "check": "Open it."}],
            "exists_already": [], "rules": [], "tests": [], "unknown": []}


def plan(blocking=False, files=("src/clock.py",)):
    return {"title": "Repair the clock", "size": "S", "approach": "Remove the offset.",
            "requirements": [{"id": "R1", "text": "When the page opens, the system must show the time.", "source": "Giờ mới"}],
            "steps": [{"title": "Remove it", "change": "Delete the line.", "files": list(files), "requirements": ["R1"]}],
            "tests": [{"requirement": "R1", "file": "tests/clock.py", "check": "The time is correct."}],
            "not_in_scope": [], "risks": [], "questions": [{"text": "Múi giờ nào?", "blocking": blocking}]}


def edit(text="a = 2\n", name="src/clock.py"):
    def work(folder):
        (folder / name).write_text(text)
        return {"summary": "Done.", "steps": [{"number": 1, "state": "done", "note": ""}],
                "differences": [], "not_checked": []}
    return work


PASSES = f'"{sys.executable}" -c "import sys; sys.exit(\'a = 2\' not in open(\'src/clock.py\').read())"'


class PlanBase(Base):
    def setUp(self):
        super().setUp()
        self.origin = self.make_repo()
        git(self.root, "clone", "-q", "repo", "clone")
        self.clone = self.root / "clone"
        for name, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            git(self.clone, "config", name, value)
        self.config = pipeline.Config(self.clone, checks=(PASSES,))
        self.store.add_item(BUG_FORM, PNG)
        pipeline.run(self.store, self.config, FakeClaude())


class RpiTests(PlanBase):
    def state(self, path):
        return [repo.git(path, *line.split()) for line in ("status --porcelain", "for-each-ref", "rev-parse HEAD")]

    def test_plan_reads_only_and_keeps_the_pictures(self):
        ask, steps = FakeClaude(research(), plan()), []
        number = rpi.make_plan(self.store, self.config, 1, ask, steps.append)
        self.assertEqual(steps, ["english", "research", "plan", "review"])
        self.assertEqual([(call["write"], call["pictures"]) for call in ask.calls], [(False, [PNG])] * 3)
        self.assertNotIn(str(self.clone), str(ask.calls[0]["folder"]))
        row = self.store.plan(number)
        self.assertEqual((row["branch"], row["base"], row["warnings"]), ("fix/t-0001-repair-the-clock", "origin/main", []))
        self.assertEqual(self.store.draft(1)["state"], "approved")
        self.assertIn("R1: When the page opens", (self.store.folder / "plans" / "T-0001-plan-1.md").read_text("utf-8"))

    def test_serious_problem_in_the_review_gives_a_new_version(self):
        ask = FakeClaude(research(), plan(), dict(plan(), title="Second version"))
        ask.review = [{"problem": "The button does nothing.", "effect": "wrong_result", "evidence": "src/clock.py:1"}]
        rpi.make_plan(self.store, self.config, 1, ask)
        self.assertIn("The button does nothing.", ask.calls[-1]["text"])
        row = self.store.plan(1)
        self.assertEqual((row["plan"]["title"], len(row["stats"])), ("Second version", 5))
        self.assertIn("The button does nothing.", cards.plan_card(row))
        ask = FakeClaude(plan())
        ask.review = [dict(ask_problem, effect="minor") for ask_problem in row["review"]]
        rpi.revise_plan(self.store, self.config, 1, "ok", ask)
        self.assertEqual(len(ask.calls), 2)

    def test_failed_step_leaves_the_draft_open(self):
        with self.assertRaises(claude_cli.ClaudeError):
            rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), claude_cli.ClaudeError("limit")))
        self.assertEqual((self.store.draft(1)["state"], self.store.plan(1)), ("draft", None))

    def test_requirement_can_quote_the_expected_result(self):
        task = {"title": "Clock", "what": "It is late.", "done_when": ["The clock is correct."]}
        body = plan()
        for words, count in (("The clock is correct", 0), ("Something else", 1)):
            body["requirements"][0]["source"] = words
            with self.subTest(words):
                self.assertEqual(len(rpi.check_plan(body, task, self.root)), count)

    def test_plan_warnings(self):
        bad = plan()
        bad["steps"][0].update(requirements=["R9"], files=["src"])
        bad["requirements"][0]["source"], bad["tests"] = "Giờ mới (và nhanh hơn)", []
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research("ghost.py"), bad))
        text = " ".join(self.store.plan(1)["warnings"])
        for part in ("ghost.py", "R1 has no step", "R1 has no test", "R9", "one file: src",
                     "words that are not in the task: Giờ mới (và"):
            self.assertIn(part, text)

    def test_task_that_names_a_branch_starts_from_it(self):
        git(self.origin, "branch", "feat/new-clock")
        git(self.clone, "fetch", "-q")
        self.assertEqual(repo.base(self.clone, "src/clock.py, xem feat/new-clock", "origin/main"), "origin/feat/new-clock")
        self.assertEqual(repo.base(self.clone, "feat/ghost", "origin/main"), "origin/main")

    def test_old_local_copy_gives_a_warning(self):
        (self.origin / "new.txt").write_text("x")
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-qm", "second")
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        self.assertIn("git fetch", self.store.plan(1)["warnings"][0])

    def test_blocking_question_stops_the_build_until_the_answer(self):
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan(blocking=True)))
        ask = FakeClaude()
        self.assertIsNone(rpi.build(self.store, self.config, 1, ask))
        ask.results = [plan()]
        self.assertEqual(rpi.revise_plan(self.store, self.config, 1, "UTC+7", ask), 2)
        self.assertIn("UTC+7", ask.calls[0]["text"])
        self.assertEqual(self.store.plan(1)["state"], "replaced")
        self.assertIsNone(rpi.build(self.store, self.config, 1, ask))
        self.assertEqual(self.store.plan(2)["task"]["notes"], ["UTC+7"])

    def test_build_and_push(self):
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        before, remote = self.state(self.clone), self.state(self.origin)
        self.assertFalse(rpi.push(self.store, 1))
        ask = FakeClaude(edit())
        result = rpi.build(self.store, self.config, 1, ask)
        self.assertTrue(ask.calls[0]["write"] and result["passed"])
        self.assertEqual((result["files"], result["outside_plan"]), ([("M", "src/clock.py")], []))
        self.assertEqual(result["not_touched"], ["tests/clock.py"])
        self.assertEqual((self.state(self.clone), self.state(self.origin)), (before, remote))
        self.assertIsNone(rpi.build(self.store, self.config, 1, ask))
        self.assertTrue(rpi.push(self.store, 1))
        self.assertEqual(repo.git(self.origin, "show", "fix/t-0001-repair-the-clock:src/clock.py"), "a = 2")
        self.assertEqual(repo.git(self.origin, "rev-parse", "main"), remote[2])

    def test_failed_check_goes_back_to_the_model_and_then_stops(self):
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        ask = FakeClaude(edit("bad"), edit())
        self.assertTrue(rpi.build(self.store, self.config, 1, ask)["passed"])
        self.assertIn("failed_checks", ask.calls[1]["text"])
        self.store.move_plan(1, "built", "waiting")
        ask = FakeClaude(*[edit("bad", "other.py")] * (rpi.REPAIRS + 1))
        result = rpi.build(self.store, self.config, 1, ask)
        self.assertEqual((result["passed"], result["outside_plan"]), (False, ["other.py"]))
        self.assertEqual(self.store.plan(1)["state"], "waiting")
        self.assertFalse(rpi.push(self.store, 1))
        self.assertIn("CHƯA ĐẠT", cards.result_card(self.store.plan(1)))

    def test_commit_has_generated_files_but_not_the_waste_of_a_check(self):
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        write = f'"{sys.executable}" -c "open(\'{{}}\', \'w\').write(\'x\')"'
        config = pipeline.Config(self.clone, setup=(write.format("cache 1.tmp"),), generate=(write.format("made.sql"),),
                                 checks=(PASSES, write.format("waste.tmp"), write.format("other.txt")))
        (self.origin / "other.txt").write_text("keep")
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-qm", "second")
        git(self.clone, "pull", "-q")
        self.store.move_plan(1, "waiting", "replaced")
        self.store.db.execute("UPDATE draft SET state='draft'")
        rpi.make_plan(self.store, config, 1, FakeClaude(research(), plan()))
        result = rpi.build(self.store, config, 2, FakeClaude(edit()))
        self.assertTrue(result["passed"], result["checks"])
        self.assertEqual([path for _, path in result["files"]], ["made.sql", "src/clock.py"])
        self.assertEqual(result["changed_by_checks"], ["other.txt"])
        shown = repo.git(Path(result["folder"]), "show", "--name-only", "--format=", "HEAD").split()
        self.assertEqual(shown, ["made.sql", "src/clock.py"])

    def test_build_without_a_check_is_refused(self):
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        with self.assertRaisesRegex(repo.RepoError, "--check"):
            rpi.build(self.store, pipeline.Config(self.clone), 1, FakeClaude())
        self.assertEqual(self.store.plan(1)["state"], "waiting")

    def test_fault_from_the_verification_goes_back_to_the_author(self):
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        bad = {"requirements": [{"id": "R1", "state": "not_met", "evidence": "src/clock.py:1"}], "problems": []}
        ask, steps = FakeClaude(edit(), edit("a = 2\nc = 3\n")), []
        ask.verdicts = [bad]
        result = rpi.build(self.store, self.config, 1, ask, steps.append)
        self.assertTrue(result["passed"])
        self.assertIn("src/clock.py:1", ask.calls[1]["text"])
        self.assertIn("+c = 3", ask.verified[1]["text"])
        self.assertEqual(steps, ["build", "check", "verify"] * 2 + ["report"])
        self.assertEqual(result["verification"]["requirements"][0]["state"], "cannot_tell", "the agent said nothing")
        self.assertIn("Test đạt.", cards.result_card(self.store.plan(1)))
        self.store.move_plan(1, "built", "waiting")
        ask = FakeClaude(*[edit()] * (rpi.REPAIRS + 1))
        ask.verdicts = [bad] * (rpi.REPAIRS + 1)
        self.assertFalse(rpi.build(self.store, self.config, 1, ask)["passed"])
        self.assertIn("KHÔNG ĐẠT: R1", cards.result_card(self.store.plan(1)))

    def test_more_checks_when_a_file_matches(self):
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        config = pipeline.Config(self.clone, checks=(PASSES,), when=(("src/*", ("echo formal",)), ("docs/*", ("exit 1",))))
        result = rpi.build(self.store, config, 1, FakeClaude(edit()))
        self.assertEqual([item["command"] for item in result["checks"]], [PASSES, "echo formal"])

    def use(self, *answers, files="src/*", error=None):
        """Build with a browser that does not exist. Return the result and the actions."""
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        page, acts = mock.MagicMock(), []
        page.__enter__.return_value = page
        page.look.return_value, page.picture.return_value = {"text": "giờ mới", "controls": ["", "", "", "3 | button | Lưu"]}, PNG
        page.act.side_effect = lambda action: acts.append((action["do"], action["control"]))
        product = mock.MagicMock(side_effect=error)
        config = pipeline.Config(self.clone, checks=(PASSES,), browser={"start": "x", "url": "http://localhost:1", "when": [files]})
        self.ask = FakeClaude(*answers)
        with mock.patch.object(browser, "Browser", return_value=page), mock.patch.object(browser, "product", product):
            return rpi.build(self.store, config, 1, self.ask), acts

    @staticmethod
    def seen(state="works", *actions, done=True):
        return {"actions": [{"do": do, "control": 3, "text": ""} for do in actions], "done": done, "problems": [],
                "results": [{"id": "R1", "state": state, "evidence": "The page shows the new time.", "picture": 1}]}

    def test_browser_uses_the_changed_part(self):
        result, acts = self.use(edit(), self.seen("cannot_tell", "click", "wait", done=False), self.seen())
        self.assertEqual(acts, [("open", -1), ("click", 3), ("wait", 3)])
        self.assertTrue(result["passed"])
        self.assertEqual(result["browser"]["actions"][0], {"do": "click", "control": 3, "text": "", "on": "3 | button | Lưu", "result": "done"})
        self.assertIn("The page shows the new time.", self.ask.reported)
        self.assertIn("actions_before", self.ask.calls[-1]["text"])
        [(path, caption)] = cards.pictures(self.store.plan(1))
        self.assertEqual(Path(path).read_bytes(), PNG)
        self.assertIn("Chạy đúng: R1", caption)
        self.assertIn("Chạy đúng: R1", cards.result_card(self.store.plan(1)))

    def test_fault_in_the_browser_goes_back_to_the_author(self):
        result, _ = self.use(edit(), self.seen("fails"), edit("a = 2\nc = 3\n"), self.seen())
        self.assertIn("fails_in_the_browser", self.ask.calls[2]["text"])
        self.assertTrue(result["passed"])

    def test_no_browser_test_for_other_files_or_without_the_product(self):
        self.assertIsNone(self.use(edit(), files="web/*")[0]["browser"])
        self.store.move_plan(1, "built", "waiting")

    def test_product_that_does_not_start_is_reported(self):
        result, _ = self.use(edit(), error=browser.BrowserError("The product did not start."))
        self.assertTrue(result["passed"])
        self.assertIn("Chưa thử được: The product did not start.", cards.result_card(self.store.plan(1)))

    def test_error_in_a_build_leaves_the_plan_open(self):
        rpi.make_plan(self.store, self.config, 1, FakeClaude(research(), plan()))
        with self.assertRaises(claude_cli.ClaudeError):
            rpi.build(self.store, self.config, 1, FakeClaude(claude_cli.ClaudeError("limit")))
        with self.assertRaises(repo.RepoError):
            rpi.build(self.store, pipeline.Config(self.clone, setup=("exit 3",), checks=(PASSES,)), 1, FakeClaude())
        self.assertEqual(self.store.plan(1)["state"], "waiting")


def match(key, same_as, certain=True, adds=("bấm hai lần",)):
    return {"key": key, "same_as": same_as, "certain": certain, "reason": "Cùng đồng hồ.", "adds": list(adds)}


class EnglishTests(PlanBase):
    """All agents after the intake read and write one language."""

    TRANSLATED = {"Đồng hồ bị trễ": "The clock is late", "Giờ mới": "The new time"}
    TEXT = {"text": "Múi giờ nào?", "english": "Which time zone is correct?", "blocking": False}

    def translate(self, text):
        return self.TRANSLATED.get(text) or in_quotes(text)

    def make(self, *results, **extra):
        self.ask = FakeClaude(*results)
        self.ask.write_english = self.translate
        for name, value in extra.items():
            setattr(self.ask, name, value)
        return rpi.make_plan(self.store, self.config, 1, self.ask)

    def english_plan(self, **extra):
        body = dict(plan(), questions=[self.TEXT], **extra)
        body["requirements"][0]["source"] = "The new time"
        return body

    def test_agents_read_the_translation_and_the_review_reads_both(self):
        self.make(research(), self.english_plan(), unclear=['"bấm hai lần" is a fault, or a step.'])
        self.assertEqual(len(self.ask.wrote), 1)
        for number, call in enumerate(self.ask.calls):
            data = json.loads(call["text"])
            with self.subTest(number):
                self.assertEqual((data["task"]["title"], data["task"]["done_when"]), ("The clock is late", ["The new time"]))
                self.assertIn("unclear", data["task"])
                self.assertEqual("words_before_translation" in data, number == 2)
        self.assertEqual(data["words_before_translation"]["title"], "Đồng hồ bị trễ")
        self.assertEqual(data["plan"]["questions"], ["Which time zone is correct?"])
        row = self.store.plan(1)
        self.assertEqual(row["warnings"], [])
        self.assertEqual(row["words_before_translation"]["title"], "Đồng hồ bị trễ")
        self.assertIn("Múi giờ nào?", cards.plan_card(row))
        self.assertIn("> Tóm tắt: Đồng hồ bị trễ", rpi.plan_markdown(row))

    def test_task_in_english_from_the_intake_needs_no_call(self):
        task = {"title": "Fix the clock", "type": "bug", "what": "The clock is late.", "done_when": ["The clock is correct."]}
        ask = FakeClaude()
        self.assertEqual(english.translate(task, ask, False), (task, [], []))
        self.assertEqual(ask.wrote, [])
        # Text without accents looks like English. A person typed it, so the call is necessary.
        self.assertEqual(len(english.translate(dict(task, notes=["dong ho sai gio"]), ask, True)[2]), 1)

    def test_bad_translation_gets_one_more_try_and_then_a_warning(self):
        task = {"title": "Giảm 10% cho mã TET10", "what": "Xem src/total.js."}
        answers = iter(["The code gives a discount.", "See src/total.js.", "Mã TET10 giảm 10%."])
        ask = FakeClaude()
        ask.write_english = lambda text: next(answers)
        result, warnings, stats = english.translate(task, ask, True)
        self.assertEqual((len(stats), result["what"]), (2, "See src/total.js."))
        [again] = ask.wrote[1]
        self.assertEqual(again["faults"], ["This is missing: 10", "This is missing: TET10"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("not in English", warnings[0])

    def test_faults(self):
        for text, part in (("Đồng hồ bị trễ.", "not all in English"), ("You should stop.", "should"), ("It isn't there.", "isn't"),
                           ("The page is loading.", "is loading"), ("It has been removed.", "has been"),
                           (" ".join(["word"] * 26), "26 words"), ("Done \U0001f389", "emoji")):
            with self.subTest(text):
                self.assertIn(part, " ".join(english.faults(text)))
        for text in ('Change the label "Lưu lại, sẽ không mất" in `should.py`.', "The file is missing.", "In May, stop.",
                     " ".join(["word"] * 25) + ". Then stop."):
            with self.subTest(text):
                self.assertEqual(english.faults(text), [])

    def test_faulty_text_of_a_step_is_written_again(self):
        better = {"It should not add one.": "It must not add one.", "It could fail on port 80.": "It can fail.",
                  "Users shouldn't see it.": "Users see it."}
        ask = FakeClaude()
        ask.write_english = lambda text: better[text]
        value = {"rules": list(better), "source": "Đồng hồ", "files": ["src/may.py"]}
        result, count, _ = english.enforce(value, ask)
        # The second text lost a number, and the third one lost a "not". The old text is better than a wrong one.
        self.assertEqual(result["rules"], ["It must not add one.", "It could fail on port 80.", "Users shouldn't see it."])
        self.assertEqual(count, {"texts": 3, "rewritten": 1, "open": 2})
        self.assertEqual((result["source"], result["files"]), (value["source"], value["files"]))
        with mock.patch.object(english, "_write", side_effect=claude_cli.ClaudeError("limit")):
            self.assertEqual(english.enforce(value, ask)[0], value)

    def test_answer_of_the_owner_is_translated(self):
        self.make(research(), self.english_plan())
        self.TRANSLATED = {**self.TRANSLATED, "Dùng giờ mới": "Use the new time."}
        self.ask.results = [self.english_plan()]
        self.assertEqual(rpi.revise_plan(self.store, self.config, 1, "Dùng giờ mới", self.ask), 2)
        self.assertEqual([item["text"] for item in self.ask.wrote[-1]], ["Dùng giờ mới"], "the task is in English already")
        self.assertTrue(self.ask.calls[-2]["text"].endswith("Use the new time."))
        row = self.store.plan(2)
        self.assertEqual((row["task"]["notes"], row["words_before_translation"]["notes"]), (["Use the new time."], ["Dùng giờ mới"]))

    def test_plan_of_an_older_version_is_translated_at_the_next_answer(self):
        self.make(research(), self.english_plan())
        body = json.loads(self.store.db.execute("SELECT body FROM plan").fetchone()[0])
        body["task"] = body.pop("words_before_translation")
        body.pop("translation_warnings")
        with self.store.db:
            self.store.db.execute("UPDATE plan SET body=?", (json.dumps(body),))
        self.ask.results = [self.english_plan()]
        rpi.revise_plan(self.store, self.config, 1, "ok", self.ask)
        self.assertEqual(self.store.plan(2)["task"]["title"], "The clock is late")

    def test_report_is_in_english_and_the_phone_gets_the_words_of_the_owner(self):
        self.make(research(), self.english_plan())
        work = edit()
        self.ask.results = [lambda folder: dict(work(folder), summary="It should work.")]
        self.TRANSLATED = {"It should work.": "It works."}
        result = rpi.build(self.store, self.config, 1, self.ask)
        self.assertEqual((result["summary"]["result"], result["report"]["summary"]), ("It is done.", "It works."))
        self.assertNotIn("Múi giờ", self.ask.calls[-1]["text"] + self.ask.verified[-1]["text"] + self.ask.reported)
        self.assertIn("Xong.", cards.result_card(self.store.plan(1)))


class RepeatTests(Base):
    def read(self, text, *results, same=(), config=pipeline.Config()):
        self.ask = FakeClaude(*results)
        self.ask.same = same if isinstance(same, Exception) else list(same)
        self.store.add_item(text, None)
        return pipeline.run(self.store, config, self.ask)

    def compare(self):
        found = repeats.compare_open(self.store, self.ask)
        return found.joined, found.possible, len(found.started)

    def states(self):
        return [row["state"] for row in self.store.drafts()]

    def test_first_chat_needs_no_compare(self):
        self.read("x", extraction())
        self.assertEqual(self.ask.compared, [])

    def test_certain_repeat_is_joined_and_the_code_step_does_not_run(self):
        config = pipeline.Config(self.make_repo(), "main")
        self.read("x", extraction(), grounding(0, 1))
        numbers, _ = self.read("y", extraction(), grounding(0), same=[match("N1", "T-0001")], config=config)
        self.assertEqual(self.states(), ["draft", "draft", "duplicate", "draft"])
        self.assertEqual(numbers, [3, 4])
        sent = json.loads(self.ask.calls[1]["text"])["drafts"]
        self.assertEqual([item["title"] for item in sent], ["Report the state of the branch"])
        self.assertIn("size", self.store.draft(4)["draft"])
        self.assertEqual([row["id"] for row in self.store.repeats(1)], ["T-0003"])

    def test_possible_repeat_stays_open(self):
        self.read("x", extraction())
        self.read(BUG_FORM, same=[match("N1", "T-0001", certain=False)])
        self.assertEqual(self.states(), ["draft"] * 3)
        row = self.store.draft(3)
        self.assertIn("Có thể trùng", cards.card(row))
        self.assertIn("join:3", json.dumps(cards.buttons(row)))

    def test_false_answers_are_not_used(self):
        self.read("x", extraction())
        self.read("y", extraction(), same=[match("N1", "T-0009"), match("T-0002", "T-0001"), match("N1", "N2")])
        self.assertEqual(self.states(), ["draft"] * 4)

    def test_new_facts_are_words_of_the_repeat_only(self):
        self.read("x", extraction())
        self.read(BUG_FORM, same=[match("N1", "T-0001", adds=("Ghi chú:  Bấm hai lần", "đồng hồ bị trễ", "Giờ cũ",
                                                             "The clock is correct."))])
        self.assertEqual(self.store.draft(3)["draft"]["same"]["adds"], ["Ghi chú:  Bấm hai lần"])

    def test_equal_words_remove_the_doubt_of_the_model(self):
        chat = {"messages": [message(1, "đồng hồ ở trang chủ bị trễ một tiếng", picture="")], "drafts": [draft()]}
        self.read("x", chat)
        self.read("y", chat, same=[match("N1", "T-0001", certain=False)])
        self.read("z", chat)
        self.assertEqual(self.states(), ["draft", "duplicate", "draft"], "words alone do not join two tasks")
        self.ask.same = [match("T-0003", "T-0001", certain=False)]
        self.assertEqual(self.compare(), ([3], [], 0))

    def test_two_tasks_with_a_plan_are_only_reported(self):
        self.read("x", extraction())
        for number in (1, 2):
            self.store.decide(number, "approved")
            self.store.add_plan(number, {})
        self.ask.same = [match("T-0002", "T-0001")]
        self.assertEqual(self.compare(), ([], [], 1))
        self.assertEqual(self.states(), ["approved"] * 2)

    def test_split_holds_for_a_new_version_and_in_both_directions(self):
        self.read("x", extraction())
        self.read(BUG_FORM, same=[match("N1", "T-0001")])
        self.store.split(3)
        number = self.store.replace(1, draft("New title"))
        self.ask.same = [match(f"T-000{number}", "T-0003")]
        self.assertEqual(self.compare(), ([], [], 0))

    def test_chain_goes_to_the_first_task(self):
        self.read("x", extraction())
        self.read("y", extraction(), same=[match("N2", "N1"), match("N1", "T-0001")])
        self.assertEqual([row["id"] for row in self.store.repeats(1)], ["T-0003", "T-0004"])

    def test_failed_compare_keeps_the_drafts(self):
        self.read("x", extraction())
        numbers, warnings = self.read(BUG_FORM, same=claude_cli.ClaudeError("limit"))
        self.assertEqual(self.states(), ["draft"] * 3)
        self.assertIn("limit", warnings[-1])
        self.assertTrue(self.store.not_compared())

    def test_split_stays_split(self):
        self.read("x", extraction())
        self.read(BUG_FORM, same=[match("N1", "T-0001")])
        self.assertEqual(self.store.split(3), 1)
        self.assertIsNone(self.store.split(3))
        self.ask.same = [match("T-0003", "T-0001")]
        self.assertEqual(self.compare(), ([], [], 0))
        self.assertEqual(self.states(), ["draft"] * 3)

    def test_new_version_keeps_its_repeats(self):
        self.read("x", extraction())
        self.read(BUG_FORM, same=[match("N1", "T-0001")])
        number = self.store.replace(1, draft("New title"))
        self.assertEqual([row["id"] for row in self.store.repeats(number)], ["T-0003"])

    def test_closed_task_gets_no_repeat(self):
        self.read("x", extraction())
        self.read(BUG_FORM, same=[match("N1", "T-0001", certain=False)])
        self.store.decide(1, "rejected")
        self.assertFalse(self.store.join(3))
        self.ask.same = []
        self.compare()
        self.assertEqual([item["key"] for item in self.ask.compared[-1]["requests"]], ["T-0002", "T-0003"])

    def test_task_with_a_plan_stays_and_an_older_draft_joins_it(self):
        self.read("x", extraction())
        self.read(BUG_FORM)
        self.store.decide(3, "approved")
        self.store.add_plan(3, {})
        self.ask.same = [match("T-0001", "T-0003")]
        self.assertEqual(self.compare(), ([1], [], 0))
        self.assertEqual(self.states(), ["duplicate", "draft", "approved"])

    def test_plan_and_task_file_get_the_words_of_the_repeat(self):
        self.read("x", extraction())
        self.read(BUG_FORM, same=[match("N1", "T-0001")])
        task = rpi._task(self.store.draft(1)["draft"], self.store.repeats(1))
        self.assertIn("bấm hai lần", task["same_request_again"][0])
        self.assertIn("bấm hai lần", pipeline.approve(self.store, 1).read_text(encoding="utf-8"))


def shown(text):
    """Return the length that Telegram counts: without the tags."""
    return len(html.unescape(re.sub("<[^>]*>", "", text)))


class CardTests(unittest.TestCase):
    def row(self, **extra):
        return {"number": 1, "id": "T-0001", "batch": 1, "state": "draft", "draft": draft(**extra), "quotes": ["a < b"]}

    def test_card_escapes_html(self):
        self.assertIn("a &lt; b", cards.card(self.row(what="<b>x")))
        self.assertIn("&lt;b&gt;x", cards.card(self.row(what="<b>x")))

    def test_long_card_fits_in_one_message(self):
        long = ["word " * 200] * 9
        text = cards.card(self.row(what="w " * 3000, why="y " * 900, done_when=long, assumptions=long, findings=long,
                                   warnings=long, questions=[{"text": long[0], "blocking": True}] * 9))
        self.assertLessEqual(shown(text), cards.LIMIT)
        self.assertEqual(text.count("<b>"), text.count("</b>"))


class TelegramServer(BaseHTTPRequestHandler):
    """A small copy of the Bot API over real HTTP."""

    def _reply(self, data, code=200):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._reply(PNG)

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        method = self.path.rsplit("/", 1)[1]
        state = self.server.state
        if method == "sendDocument":
            state["files"] += b'name="document"; filename="T-0001-plan-' in data
            self._reply(b'{"ok":true,"result":{}}')
            return
        body = json.loads(data)
        if method in state["fail"]:
            self._reply(b"{}", state["fail"][method])
            return
        result = True
        if method == "getUpdates":
            result = [item for item in state["updates"] if item["update_id"] >= body["offset"]]
        elif method == "getMe":
            result = {"username": "test_bot"}
        elif method == "getFile":
            result = {"file_path": "photos/1.png"}
        else:
            state["sent"].append((method, body))
            if method == "sendMessage":
                result = {"message_id": len(state["sent"])}
        self._reply(json.dumps({"ok": True, "result": result}).encode())

    def log_message(self, *args):
        pass


class NoTalk:
    """The agents of the thread for questions. This test has no question."""

    def __call__(self, *_, **__):
        raise claude_cli.ClaudeError("no agent")


class BotBase(Base):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TelegramServer)
        self.state = self.server.state = {"updates": [], "sent": [], "fail": {}, "files": 0}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.now, self.log = 1000.0, []
        self.ask, self.talk = FakeClaude(extraction()), NoTalk()
        self.api = telegram.Api("SECRET", f"http://127.0.0.1:{self.server.server_port}")
        self.configs = [pipeline.Config()]
        self.bot = self.make_bot()

    def run_until(self, until, events=None):
        """Run the bot, then end its second thread. Windows cannot delete a file that a thread has open."""
        self.end = threading.Event()
        self.bot.forever(events, until=until)
        self.end.set()
        self.bot.listener.join(10)
        self.bot.talker.join(10)

    def make_bot(self):
        return telegram.Bot(self.api, self.store, self.configs, OWNER, clock=lambda: self.now, say=self.log.append,
                            ask=self.ask, talker_agents=lambda store, steps: self.talk)

    def push(self, sender=OWNER, **content):
        self.state["updates"].append({"update_id": len(self.state["updates"]) + 1, "message": {
            "from": {"id": sender}, "chat": {"id": sender, "type": "private"}, **content}})

    def press(self, data, sender=OWNER):
        self.state["updates"].append({"update_id": len(self.state["updates"]) + 1, "callback_query": {
            "id": "q", "from": {"id": sender}, "data": data}})

    def texts(self, method="sendMessage"):
        return [body.get("text", "") for name, body in self.state["sent"] if name == method]

    def read_two_drafts(self):
        self.push(photo=[{"file_id": "small"}, {"file_id": "large"}])
        self.push(text="đồng hồ bị trễ")
        self.bot.step()
        self.now += telegram.QUIET_SECONDS
        self.bot.step()


class BotTests(BotBase):
    def test_bot_waits_and_then_sends_one_card_for_each_draft(self):
        self.push(photo=[{"file_id": "large"}])
        self.bot.step()
        self.assertEqual(self.ask.calls, [])
        self.now += telegram.QUIET_SECONDS
        self.bot.step()
        self.assertEqual(self.ask.calls[0]["pictures"], [PNG])
        self.assertEqual(sum("T-000" in text for text in self.texts()), 2)

    def test_approve_button(self):
        self.read_two_drafts()
        self.press("approve:1")
        self.bot.step()
        self.assertTrue((self.store.folder / "approved" / "T-0001.md").is_file())
        self.assertIn("ĐÃ DUYỆT", self.texts("editMessageText")[0])

    def test_other_person_gets_nothing(self):
        self.read_two_drafts()
        count = len(self.state["sent"])
        self.push(sender=7, text="xoá hết đi")
        self.press("approve:1", sender=7)
        self.bot.step()
        self.assertEqual(len(self.state["sent"]), count)
        self.assertEqual((self.store.waiting(), self.store.draft(1)["state"]), ([], "draft"))

    def test_reply_to_a_card_makes_a_new_version(self):
        self.read_two_drafts()
        self.ask.results.append({"messages": [], "drafts": [draft("New title")]})
        self.push(text="đổi tên", reply_to_message={"message_id": self.store.draft(1)["card"]})
        self.bot.step()
        self.assertEqual(self.store.draft(3)["draft"]["title"], "New title")
        self.assertEqual(self.store.draft(1)["state"], "replaced")

    def test_message_survives_a_restart(self):
        self.push(text="đồng hồ bị trễ")
        self.bot.step()
        self.bot = self.make_bot()
        self.now += telegram.QUIET_SECONDS
        self.bot.step()
        self.assertEqual(len(self.store.drafts()), 2)

    def test_same_update_two_times_is_one_message(self):
        self.push(text="x")
        self.bot.step()
        self.store.set("offset", "0")
        self.bot.step()
        self.assertEqual(len(self.store.waiting()), 1)

    def test_claude_error_keeps_the_messages(self):
        self.ask.results = [claude_cli.ClaudeError("limit")]
        self.read_two_drafts()
        self.assertEqual(len(self.store.waiting()), 2)
        self.assertIn("limit", self.texts()[-1])

    def test_permanent_error_does_not_stop_the_bot(self):
        self.read_two_drafts()
        self.state["fail"] = {"editMessageText": 400}
        self.press("reject:1")
        self.bot.step()
        self.assertEqual(self.store.draft(1)["state"], "rejected")
        self.assertEqual(self.store.get("offset"), "4")

    def test_app_sees_a_connection_error_until_the_next_good_step(self):
        results = iter([telegram.TelegramError("Telegram request failed: 409."), [], []])
        seen = []

        def updates(offset, wait):
            return_value = next(results, None)
            if return_value is None:
                self.end.wait()  # Telegram has no news.
                return []
            if isinstance(return_value, Exception):
                raise return_value
            return return_value

        def until():
            seen.append(self.store.get("error"))
            return seen[-1] == "" and len(seen) > 2

        with mock.patch.object(self.bot, "_updates", updates), mock.patch.object(telegram.time, "sleep"):
            self.run_until(until)
        self.assertEqual(seen, ["", "Telegram request failed: 409.", ""])

    def test_messages_wait_in_their_order_for_the_connection(self):
        self.read_two_drafts()
        before = len(self.state["sent"])
        self.state["fail"] = {"sendMessage": 502, "editMessageText": 502}
        self.assertEqual(self.bot._act("reject", 1), "")
        self.bot._send("a")
        self.bot._send("b")
        self.bot._act("reject", 1)
        self.assertEqual(len(self.state["sent"]), before)
        self.bot = self.make_bot()  # The messages also stay after a restart.
        self.state["fail"] = {}
        self.bot.step()
        self.assertEqual([body.get("text", "")[:9] for _, body in self.state["sent"][before:]], ["a", "b", "<b>[ĐÃ BỎ"])
        self.assertEqual(self.store.get("outbox"), "[]")

    def test_error_does_not_show_the_token(self):
        self.state["fail"] = {"getUpdates": 401}
        with self.assertRaises(telegram.TelegramError) as caught:
            self.bot.step()
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__ or caught.exception.__context__)

    def test_first_start_pairs_the_person_who_sends_the_code(self):
        self.push(sender=7, text="000000")
        self.push(sender=7, text="123456", chat={"id": -1, "type": "group"})
        self.push(text=" 123456 ")
        with mock.patch("secrets.randbelow", return_value=123456), contextlib.redirect_stdout(io.StringIO()) as out:
            api, owner = intake.connect(self.root, lambda prompt: "SECRET\n", lambda token: self.api)
        self.assertEqual(owner, OWNER)
        self.assertIn("https://t.me/test_bot", out.getvalue())
        self.assertNotIn("SECRET", out.getvalue())
        again = intake.connect(self.root, self.fail, lambda token: token)
        self.assertEqual(again, ("SECRET", OWNER))

    def test_wrong_token_is_not_kept(self):
        self.state["fail"] = {"getMe": 401}
        with self.assertRaisesRegex(telegram.TelegramError, "token is not correct"):
            intake.connect(self.root, lambda prompt: "bad", lambda token: self.api)
        self.assertFalse((self.root / "telegram.json").exists())

    def test_blank_forms_command(self):
        self.push(text="/mau")
        self.bot.step()
        self.assertEqual(self.texts()[1:], [forms.blank(kind) for kind in forms.FIELDS])

    def test_card_with_an_empty_field_has_no_approve_button(self):
        self.push(text=BUG_FORM.replace("Giờ cũ", ""))
        self.bot.step()
        self.now += telegram.QUIET_SECONDS
        self.bot.step()
        body = self.state["sent"][-1][1]
        self.assertNotIn("approve:1", json.dumps(body["reply_markup"]))
        self.assertIn("Còn thiếu", body["text"])
        self.push(text="Kết quả nhìn thấy: Giờ cũ", reply_to_message={"message_id": self.store.draft(1)["card"]})
        self.bot.step()
        self.assertIn("approve:2", json.dumps(self.state["sent"][-1][1]["reply_markup"]))

    def test_question_button(self):
        self.read_two_drafts()
        self.press("ask:1")
        self.bot.step()
        self.assertIn("Cái đồng hồ nào vậy anh?", self.texts()[-1])


class BotRepeatTests(BotBase):
    def send(self, *updates):
        for text in updates:
            self.push(text=text)
        self.bot.step()
        self.now += telegram.QUIET_SECONDS
        self.bot.step()

    def last_keys(self):
        return json.dumps([body["reply_markup"] for name, body in self.state["sent"]
                           if name == "sendMessage" and "reply_markup" in body][-1])

    def test_repeat_gives_one_message_and_can_be_split(self):
        self.read_two_drafts()
        self.ask.same = [match("N1", "T-0001")]
        self.send(BUG_FORM)
        told = [text for text in self.texts() if "Đã gộp" in text]
        self.assertEqual(len(told), 1)
        self.assertIn("T-0003 vào T-0001", told[0])
        self.assertFalse(any("T-0003 ·" in text for text in self.texts()), "no card for the repeat")
        self.assertIn("Đã được nhắc lại", self.texts("editMessageText")[-1])
        self.press("split:3")
        self.bot.step()
        self.assertEqual(self.store.draft(3)["state"], "draft")
        self.assertIn("T-0003 ·", self.texts()[-1])
        self.assertNotIn("Đã được nhắc lại", self.texts("editMessageText")[-1])

    def test_command_joins_the_old_repeats(self):
        self.read_two_drafts()
        self.send(BUG_FORM)
        self.ask.same = [match("T-0003", "T-0001"), match("T-0002", "T-0001", certain=False)]
        self.push(text="/trung")
        self.bot.step()
        self.assertEqual([row["state"] for row in self.store.drafts()], ["draft", "draft", "duplicate"])
        self.assertIn("join:2", self.last_keys())
        self.press("join:2")
        self.bot.step()
        self.assertEqual(self.store.draft(2)["state"], "duplicate")
        self.assertIn("split:2", self.last_keys())

    def test_bot_compares_the_old_tasks_alone_and_one_time(self):
        self.read_two_drafts()
        self.store.set("compared", "[]")  # The tasks of an older version have no mark.
        self.ask.same, self.ask.compared = [match("T-0002", "T-0001")], []
        count = len(self.texts())
        self.bot.step()
        self.bot.step()
        self.assertEqual(len(self.ask.compared), 1)
        self.assertEqual(self.store.draft(2)["state"], "duplicate")
        self.assertEqual(len(self.texts()), count + 1, "one message only")

    def test_bot_is_silent_without_a_repeat_and_waits_after_an_error(self):
        self.read_two_drafts()
        self.store.set("compared", "[]")
        self.ask.same, self.ask.compared = claude_cli.ClaudeError("limit"), []
        count = len(self.texts())
        self.bot.step()
        self.bot.step()
        self.assertEqual(len(self.ask.compared), 1)
        self.ask.same = []
        self.now += telegram.COMPARE_AGAIN_SECONDS
        self.bot.step()
        self.bot.step()
        self.assertEqual(len(self.ask.compared), 2)
        self.assertEqual(len(self.texts()), count)

    def test_a_known_doubt_is_shown_again_only_on_the_command(self):
        self.read_two_drafts()
        self.ask.same = [match("T-0002", "T-0001", certain=False)]
        counts = []
        for command in (None, None, "/trung"):
            self.store.set("compared", "[]")
            if command:
                self.push(text=command)
            self.bot.step()
            counts.append(len(self.texts()))
        self.assertEqual(counts[0], counts[1])
        self.assertGreater(counts[2], counts[1])
        self.assertNotIn(cards.NO_REPEATS, self.texts())

    def test_command_without_repeats(self):
        self.read_two_drafts()
        self.push(text="/trung")
        self.bot.step()
        self.assertEqual(self.texts()[-1], cards.NO_REPEATS)


class ManyRepoTests(BotBase):
    """With more than one repository, the bot asks where the messages belong before it reads them."""

    def setUp(self):
        super().setUp()
        self.ask.results = []
        path = self.make_repo()
        self.configs = [pipeline.Config(path, "main", name="web"), pipeline.Config(path, "main", name="server")]
        self.bot = self.make_bot()

    def step(self, data=""):
        if data:
            self.press(data)
        self.bot.step()

    def send(self, text=BUG_FORM, answer="inbox:web"):
        self.push(text=text)
        self.step()
        self.now += telegram.QUIET_SECONDS
        self.step()
        if answer:
            self.step(answer)

    def keys(self):
        return [json.dumps(body.get("reply_markup")) for name, body in self.state["sent"] if name == "sendMessage"][-1]

    def test_question_comes_before_the_reading(self):
        self.send(answer="")
        self.assertIn("việc gì?", self.texts()[-1])
        self.assertIn("inbox:server", self.keys())
        self.assertEqual((self.store.drafts(), self.store.get("inbox")), ([], "1"))
        count = len(self.texts())
        self.bot = self.make_bot()
        self.now += 1000
        self.step()
        self.assertEqual(len(self.texts()), count, "one question for the same messages")
        self.step("inbox:other")
        self.assertEqual(self.store.drafts(), [])
        self.step("inbox:server")
        self.assertEqual(self.store.draft(1)["draft"]["repo"], "server")
        self.assertIn("· server", self.texts()[-1])
        self.assertEqual(self.store.get("inbox"), "")

    def test_question_comes_back_after_an_error(self):
        self.ask.results = [claude_cli.ClaudeError("No quota.")]
        self.send("chat")
        self.assertIn("No quota.", self.texts()[-2])
        self.assertIn("inbox:web", self.keys())
        self.assertEqual(self.store.get("inbox"), "1")

    def test_tasks_of_different_repositories_are_not_compared(self):
        self.send()
        self.send(answer="inbox:server")
        self.assertEqual(self.ask.compared, [])
        self.ask.same = [match("N1", "T-0001")]
        self.send()
        self.assertEqual([item["key"] for item in self.ask.compared[0]["requests"]], ["T-0001", "N1"])
        self.assertEqual(self.store.draft(3)["state"], "duplicate")

    def test_owner_moves_a_task(self):
        self.ask.results = [extraction(), grounding(0, 1, line=1)]
        self.send("chat")
        self.assertTrue(self.store.draft(1)["draft"]["where"])
        self.step("repo:1")
        self.assertIn("move:1:server", self.keys())
        self.ask.results = [grounding(0, line=2)]
        self.step("move:1:server")
        new = self.store.draft(3)
        self.assertEqual((new["draft"]["repo"], new["draft"]["where"][0]["line"]), ("server", 2))
        self.assertEqual(self.store.draft(1)["state"], "replaced")
        self.step("move:3:server")
        self.assertEqual(len(self.store.drafts()), 3)

    def test_plan_uses_the_repository_of_the_task(self):
        self.configs[1].ref = "does-not-exist"
        self.bot = self.make_bot()
        self.send(answer="inbox:server")
        self.step("plan:1")
        self.assertIn("rev-parse", self.texts()[-1])
        self.configs.pop()
        self.bot = self.make_bot()
        self.step("plan:1")
        self.assertIn("no repository with the name server", self.texts()[-1])

    def test_app_gives_the_repository_with_the_request(self):
        self.store.add_item("from the phone", None)
        for repo, result in (("other", "no_repo"), ("server", "done")):
            self.bot.order(json.dumps({"id": "k", "do": "add", "note": BUG_FORM, "repo": repo}))
            self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], result)
        self.assertEqual([row["draft"]["repo"] for row in self.store.drafts()], ["server"])
        self.assertEqual([row["text"] for row in self.store.waiting()], ["from the phone"])

    def test_tasks_of_an_older_version_get_the_first_repository(self):
        self.store.add_batch([], "", [], [], [], [(draft("A"), []), (dict(draft("B"), repo="server"), [])])
        self.make_bot()
        self.assertEqual([row["draft"]["repo"] for row in self.store.drafts()], ["web", "server"])


class FakeAgents:
    """It answers as each agent. `limits` holds the agents without quota, and `broken` the ones that fail."""

    def __init__(self, ask):
        self.ask, self.limits, self.broken, self.names = ask, {}, set(), []

    def __call__(self, name, system, text, pictures, schema, **options):
        if name in self.limits:
            raise claude_cli.LimitError("limit", self.limits[name], name if name == "opus" else "")
        if name in self.broken:
            raise claude_cli.ClaudeError(f"{name} is not installed.")
        self.names.append(name)
        return self.ask(system, text, pictures, schema, step="", **options)


class AgentTests(Base):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.run = FakeAgents(lambda system, text, *args, **options: ({"text": text}, {"cost_usd": 0}))
        self.agents = agents.Agents(self.store, {"build": ["codex", "sonnet"]}, run=self.run, clock=lambda: self.now)

    def ask(self, step="research", **options):
        return self.agents("", "x", [], {}, step=step, **options)

    def test_next_agent_does_the_step_when_one_has_no_quota(self):
        self.run.limits = {"opus": 5000.0}
        self.assertEqual(self.ask()[1]["agent"], "codex")
        self.run.limits = {}
        self.assertEqual(self.ask()[1]["agent"], "codex", "the bot knows the time of the reset")
        self.assertEqual(self.ask("intake")[1]["agent"], "sonnet", "the limit is for Opus only")
        self.now = 5001.0
        self.assertEqual(self.ask()[1]["agent"], "opus")

    def test_no_quota_tells_the_first_reset(self):
        self.run.limits = {"opus": 5000.0, "codex": 3000.0}
        with self.assertRaises(agents.NoQuota) as caught:
            self.ask()
        self.assertEqual((caught.exception.until, caught.exception.step), (3000.0, "research"))
        self.run.limits = {"sonnet": None, "codex": 3000.0}
        with self.assertRaises(agents.NoQuota) as caught:
            self.ask("intake")
        self.assertEqual(self.agents.free_at("haiku"), self.now + agents.UNKNOWN_SECONDS, "the limit is for all of Claude")

    def test_agent_that_fails_or_wrote_the_code_is_not_used(self):
        self.run.broken = {"codex"}
        result, stats = self.ask("build", write=True)
        self.assertEqual(stats["agent"], "sonnet")
        self.assertIn("different agent started", result["text"])
        self.assertEqual(self.ask("verify", not_by=("sonnet",))[1]["agent"], "opus")
        self.run.broken = {"codex", "opus"}
        with self.assertRaisesRegex(claude_cli.ClaudeError, "not installed"):
            self.ask()

    def test_finished_steps_do_not_run_again(self):
        def work():
            with self.agents.work("plan:1"):
                first = self.ask("intake"), self.agents.once("commit", lambda: [len(self.run.names)])
                self.ask()
                return first
        self.run.limits = {"opus": 2000.0, "codex": 2000.0}
        with self.assertRaises(agents.NoQuota):
            work()
        self.now, self.run.limits = 2001.0, {}
        self.assertEqual(work()[1], [1])
        self.assertEqual(self.run.names, ["sonnet", "opus"])
        self.assertFalse(self.store.has_results("plan:1"))
        with self.assertRaises(ValueError), self.agents.work("plan:1"):
            self.ask()
            raise ValueError
        self.assertFalse(self.store.has_results("plan:1"), "an old result can be the cause of the error")

    def test_limit_of_claude(self):
        def output(final, **info):
            return "\n".join(json.dumps(event) for event in (
                {"type": "rate_limit_event", "rate_limit_info": info}, {"type": "result", **final}))
        good = {"structured_output": {"a": 1}}
        self.assertEqual(claude_cli.parse(output(good, status="allowed_warning", resetsAt=9))[0], {"a": 1})
        bad = {"is_error": True, "result": "You've hit your limit"}
        for info, until, family in (({"status": "rejected", "resetsAt": 9, "rateLimitType": "seven_day_opus"}, 9, "opus"),
                                    ({"status": "rejected", "resetsAt": 9, "rateLimitType": "five_hour"}, 9, ""),
                                    ({"status": "allowed"}, None, "")):
            with self.subTest(info), self.assertRaises(claude_cli.LimitError) as caught:
                claude_cli.parse(output(bad, **info))
            self.assertEqual((caught.exception.until, caught.exception.family), (until, family))

    def test_answer_and_limit_of_codex(self):
        done = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 4, "output_tokens": 2}})
        warning = json.dumps({"type": "item.completed", "item": {"type": "error", "message": "hook"}})
        result, stats = codex_cli.parse(f"{warning}\n{done}", '{"a": 1}', 0)
        self.assertEqual((result, stats["input_tokens"], stats["cache_read"]), ({"a": 1}, 5, 4))
        text = "You've hit your usage limit. Upgrade to Pro, or try again at Dec 27th, 2026 8:58 AM."
        with self.assertRaises(claude_cli.LimitError) as caught:
            codex_cli.parse(json.dumps({"type": "turn.failed", "error": {"message": text}}), "", 0)
        self.assertEqual(datetime.datetime.fromtimestamp(caught.exception.until), datetime.datetime(2026, 12, 27, 8, 58))
        self.assertEqual(codex_cli.reset_time("Try again in 1 day 2 hours 3 minutes.", 10), 10 + 86400 + 7200 + 180)
        noon = datetime.datetime(2026, 12, 23, 12, 0).timestamp()
        self.assertEqual(codex_cli.reset_time("try again at 8:58 AM", noon), noon + 20 * 3600 + 58 * 60)
        self.assertIsNone(codex_cli.reset_time("Later.", 0))
        with self.assertRaises(claude_cli.ClaudeError):
            codex_cli.parse(done, "no JSON", 0)

    def test_codex_program_gets_the_files_and_the_text(self):
        def run(call, **options):
            self.assertEqual(call[call.index("--sandbox") + 1], "workspace-write")
            self.assertEqual(Path(call[call.index("-i") + 1]).read_bytes(), PNG)
            self.assertEqual(json.loads(Path(call[call.index("--output-schema") + 1]).read_text()), {"type": "object"})
            self.assertIn("đồng hồ", options["input"].decode())
            Path(call[call.index("-o") + 1]).write_text('{"a": "ồ"}', encoding="utf-8")
            return mock.Mock(stdout=b'{"type": "turn.completed"}', stderr=b"")
        with mock.patch("shutil.which", return_value="codex"), mock.patch("subprocess.run", run):
            result, _ = codex_cli.ask("", "đồng hồ", [PNG], {"type": "object"}, folder=self.root, write=True)
        self.assertEqual(result, {"a": "ồ"})


PAGE = """<!doctype html><meta charset="utf-8"><title>Clock</title><label>Tên <input></label>
<select aria-label="Zone"><option>UTC<option>VN</select>
<button onclick="out.textContent = document.querySelector('input').value + '!'; alert('hi')">Save</button><p id="out"></p>
<button onclick="fetch('https://example.com').catch(() => out.textContent = 'no network')">Send</button>
<button onclick="throw new Error('boom')">Break</button>"""


def has_browser():
    try:
        return bool(browser.find_browser())
    except browser.BrowserError:
        return False


class BrowserTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        (self.folder / "index.html").write_text(PAGE, encoding="utf-8")
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.command = f'"{sys.executable}" -m http.server {self.port} --bind 127.0.0.1'

    @unittest.skipUnless(has_browser(), "needs Edge or Chrome")
    def test_real_browser(self):
        with browser.product(self.command, self.url, self.folder), browser.Browser(self.url) as page:
            def act(do, control=-1, text=""):
                page.act({"do": do, "control": control, "text": text})
                return page.look()
            view = act("open", text="/index.html")
            self.assertEqual(view["controls"][0], "0 | input | Tên")
            self.assertIn("VN", act("choose", 1, "VN")["controls"][1])
            self.assertIn("giờ mới", act("type", 0, "giờ mới")["controls"][0])
            view = act("click", 2)
            self.assertIn("giờ mới!", view["text"])
            self.assertIn("dialog", view["errors"][0])
            self.assertIn("no network", act("click", 3)["text"])
            self.assertIn("boom", " ".join(act("click", 4)["errors"]))
            self.assertTrue(page.picture().startswith(PNG[:4]))
            for do, control, text in (("open", -1, "//example.com"), ("click", 99, ""), ("press", -1, "F1"), ("choose", 1, "x")):
                with self.subTest(do), self.assertRaises(browser.ActionError):
                    act(do, control, text)
        self.assertFalse(browser._answers(self.url), "the product stopped")

    def test_product_that_cannot_be_used(self):
        for command, url, text in (("exit 3", self.url, "did not start"), ("x", "http://example.com", "on this computer")):
            with self.subTest(url), self.assertRaisesRegex(browser.BrowserError, text):
                with browser.product(command, url, self.folder):
                    self.fail("must not start")
        with ThreadingHTTPServer(("127.0.0.1", self.port), BaseHTTPRequestHandler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            with self.assertRaisesRegex(browser.BrowserError, "already uses"):
                with browser.product(self.command, self.url, self.folder):
                    self.fail("must not use the other program")
            server.shutdown()


class QuotaTests(BotBase):
    """The bot keeps the work without quota, and the owner starts it again."""

    def setUp(self):
        super().setUp()
        self.ask.results = []
        self.fake = FakeAgents(self.ask)
        self.configs = [pipeline.Config(self.make_repo(), "main", name="web", checks=(PASSES,))]
        self.bot = self.make_bot()
        self.bot._ask = agents.Agents(self.store, run=self.fake, clock=lambda: self.now)

    def do(self, data="", *results):
        self.ask.results = list(results)
        if data:
            self.press(data)
        self.bot.step()

    def test_plan_continues_after_the_last_finished_step(self):
        self.push(text=BUG_FORM)
        self.do()
        self.now += telegram.QUIET_SECONDS
        self.do()
        self.fake.limits = {"codex": self.now + 9000}
        self.ask.watch = lambda: self.ask.wrote and self.fake.limits.update(opus=self.now + 3600)
        self.do("plan:1", research())
        self.assertIn("tạm dừng ở bước viết plan", self.texts()[-1])
        [held] = json.loads(self.store.get("held"))
        self.assertEqual((held["id"], held["task"], held["until"]), ("plan:1", "T-0001", self.now + 3600))
        self.ask.watch, self.fake.limits = lambda: None, {}
        count = len(self.ask.calls)
        self.do()
        self.assertEqual(len(self.texts("sendMessage")), len(self.texts()), "no message before the time")
        self.now += 3601
        self.do()
        self.do()
        self.assertEqual(sum("có thể đã có hạn mức lại" in text for text in self.texts()), 1)
        self.assertEqual(len(self.ask.calls), count, "the bot does not start the work")
        self.do("go:plan:1", plan())
        self.assertEqual(len(self.ask.calls), count + 2, "plan and review, no research")
        self.assertEqual(self.store.plan(1)["state"], "waiting")
        self.assertIn("nghiên cứu: opus", self.texts()[-1])
        self.assertEqual(self.store.get("held"), "[]")
        self.do("go:plan:1")
        self.assertIn("đã được xử lý", self.texts()[-1])

    def test_build_continues_with_the_changes_in_the_folder(self):
        self.store.add_item(BUG_FORM, None)
        pipeline.run(self.store, self.configs[0], FakeClaude())
        for name, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            git(self.configs[0].repo, "config", name, value)
        rpi.make_plan(self.store, self.configs[0], 1, FakeClaude(research(), plan()))
        self.fake.limits = {name: self.now + 60 for name in ("codex", "opus")}
        self.do("build:1", edit())
        self.assertIn("đối chiếu yêu cầu", self.texts()[-1])
        self.assertEqual(self.store.plan(1)["state"], "waiting")
        self.now, self.fake.limits = self.now + 61, {}
        self.do("go:build:1")
        row = self.store.plan(1)
        self.assertEqual((row["state"], row["result"]["files"]), ("built", [["M", "src/clock.py"]]))
        self.assertEqual([item["agent"] for item in row["result"]["stats"]], ["sonnet", "codex", "opus"])
        self.assertIn("Claude <noreply", repo.git(self.store.folder / "work" / "T-0001", "log", "-1", "--format=%B"))

    def test_messages_stay_in_the_inbox(self):
        self.fake.limits = {name: self.now + 100 for name in ("sonnet", "codex")}
        self.push(text="chat")
        self.do()
        self.now += telegram.QUIET_SECONDS
        self.do()
        self.assertIn("Tin mới: tạm dừng", self.texts()[-1])
        self.now, self.fake.limits = self.now + 100, {}
        self.do()
        self.assertIn("go:read:0", json.dumps(self.state["sent"][-1][1]))
        self.do("go:read:0", extraction(), grounding(0, 1, line=1))
        self.assertEqual([row["draft"]["repo"] for row in self.store.drafts()], ["web", "web"])


class DiscoverTests(BotBase):
    """The bot offers the repositories of the sessions. It runs their commands only after the owner allows them."""

    def setUp(self):
        super().setUp()
        self.ask.results = []
        self.stride = self.make_repo()
        self.settings = self.store.folder / "bot.json"
        self.write({"stride": str(self.stride)})
        self.database = self.root / "matricis.db"
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.executescript("CREATE TABLE repo(repo_id TEXT PRIMARY KEY, root_path TEXT, created_at TEXT);"
                             "CREATE TABLE session(session_id TEXT, repo_id TEXT, last_seen_at TEXT);")
        outside = mock.patch.object(discover.tempfile, "gettempdir", return_value=str(self.root / "temp"))
        outside.start()
        self.addCleanup(outside.stop)
        self.start()

    def write(self, repos):
        self.settings.write_text(json.dumps({"repos": {name: {"repo": path, "ref": "main"} for name, path in repos.items()}}))
        stamp = getattr(self, "stamp", 1000) + 1
        self.stamp = stamp
        os.utime(self.settings, (stamp, stamp))

    def start(self):
        def read():
            return intake.read_settings(self.settings)[0]
        self.finder = discover.Finder(self.store, self.settings, read, self.database)
        self.configs = read()
        self.bot = self.make_bot()
        self.bot._finder = self.finder
        self.look()

    def look(self):
        self.now += telegram.LOOK_SECONDS + 1
        self.bot.step()

    def session(self, name, *files, commit=True, seen="2026-01-01"):
        """Make a repository that a session used."""
        path = self.root / name
        path.mkdir(parents=True)
        git(path, "init", "-qb", "main")
        for file, text in files:
            (path / file).write_text(text)
        if commit:
            git(path, "add", ".")
            git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x", "--allow-empty")
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO repo VALUES(?,?,'2026-01-01')", (name, path.as_posix()))
            db.execute("INSERT INTO session VALUES(?,?,?)", (name, name, seen))
        return path

    NODE = ("package.json", '{"scripts": {"lint": "x", "test": "y", "deploy": "rm -rf /"}}'), ("package-lock.json", "{}")

    def test_new_repository_is_an_option_without_a_restart(self):
        self.assertEqual(json.loads(self.store.get("repos")), ["stride"])
        self.session("my app!", *self.NODE)
        self.look()
        self.assertEqual(json.loads(self.store.get("repos")), ["stride", "my-app"])
        self.assertIn("my-app: ", self.texts()[-1])
        self.push(text=BUG_FORM)
        self.bot.step()
        self.now += telegram.QUIET_SECONDS
        self.bot.step()
        self.assertIn("inbox:my-app", json.dumps(self.state["sent"][-1][1]))
        self.press("inbox:my-app")
        self.bot.step()
        self.assertEqual(self.store.draft(1)["draft"]["repo"], "my-app")
        count = len(self.texts())
        self.start()
        self.assertEqual(json.loads(self.store.get("repos")), ["stride", "my-app"])
        self.assertEqual(len(self.texts()), count, "the owner knows this repository")

    def test_copies_and_empty_repositories_are_not_options(self):
        self.session("temp/clone")
        self.session(".matricis/intake/work/T-0001")
        self.session("empty", commit=False)
        main = self.session("main")
        git(main, "worktree", "add", "-q", str(self.root / "tree"))
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            for path in (self.root / "tree", self.root / "gone", self.stride):
                db.execute("INSERT INTO repo VALUES(?,?,'2026-01-01')", (path.name, str(path)))
        self.look()
        self.assertEqual(json.loads(self.store.get("repos")), ["stride", "main"])

    def test_owner_allows_the_commands_before_the_first_build(self):
        path = self.session("app", *self.NODE)
        (path / "src").mkdir()
        (path / "src" / "clock.py").write_text("a = 1\n")
        git(path, "add", ".")
        git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "y")
        self.look()
        self.store.add_item(BUG_FORM, None)
        pipeline.run(self.store, self.finder.get("app"), self.ask)
        self.ask.results = [research(), plan()]
        self.press("plan:1")
        self.bot.step()
        self.press("build:1")
        self.bot.step()
        text = self.texts()[-1]
        self.assertIn("setup: npm ci\ncheck: npm run lint\ncheck: npm run test", text)
        self.assertNotIn("deploy", text)
        self.assertEqual(self.store.plan(1)["state"], "waiting")
        [data] = [key["callback_data"] for row in self.state["sent"][-2][1]["reply_markup"]["inline_keyboard"] for key in row
                  ] if "reply_markup" in self.state["sent"][-2][1] else [
                  key["callback_data"] for row in self.state["sent"][-1][1]["reply_markup"]["inline_keyboard"] for key in row]
        self.assertLessEqual(len(data), 64)
        self.press("trust:00000000:app")
        self.bot.step()
        self.assertEqual(self.finder.get("app").checks, ())
        self.press(data)
        self.bot.step()
        self.assertEqual(self.finder.get("app").checks, ("npm run lint", "npm run test"))
        self.assertIsNone(self.finder.question("app"))

    def test_app_allows_and_hides(self):
        self.session("app", *self.NODE)
        self.session("bare")
        self.look()

        def order(do, repo, note=""):
            self.bot.order(json.dumps({"id": "k", "do": do, "repo": repo, "note": note}))
            return json.loads(self.store.get("replies"))[-1]["result"]
        rows = {row["name"]: row for row in json.loads(self.store.get("repo_info"))}
        self.assertEqual(rows["bare"]["commands"], "")
        self.assertEqual(self.finder.question("bare"), "")
        self.assertEqual(order("trust", "app", "check: rm -rf /"), "old_commands")
        self.assertEqual(order("trust", "app", rows["app"]["commands"]), "done")
        self.assertEqual(order("trust", "bare"), "old_commands")
        self.assertEqual(order("hide", "app"), "done")
        self.assertEqual(json.loads(self.store.get("repos")), ["stride", "bare"])
        self.assertIsNotNone(self.finder.get("app"), "its tasks can go on")
        self.assertEqual(order("hide", "stride"), "no_repo")
        self.push(text="/repo")
        self.bot.step()
        self.assertIn("app (đang ẩn)", self.texts()[-1])
        self.press("show:app")
        self.bot.step()
        self.assertIn("app", json.loads(self.store.get("repos")))

    def test_change_of_the_settings_file(self):
        app = self.session("app", *self.NODE)
        self.look()
        self.write({"stride": str(self.stride), "Main-App": str(app)})
        self.look()
        self.assertEqual(json.loads(self.store.get("repos")), ["stride", "Main-App"])
        self.assertEqual(self.finder.get("app").name, "Main-App", "an old task uses the entry of the owner")
        self.settings.write_text("{")
        os.utime(self.settings, (9999, 9999))
        self.look()
        self.look()
        self.assertIn("The new bot.json is not in use", self.store.get("error"))
        self.assertEqual(sum("bot.json có lỗi" in text for text in self.texts()), 1)
        self.assertEqual(json.loads(self.store.get("repos")), ["stride", "Main-App"])
        self.write({"stride": str(self.stride)})
        self.look()
        self.assertEqual(self.store.get("error"), "")

    def test_commands_that_fit_the_files(self):
        for number, (files, setup, check) in enumerate((
                ({"Cargo.toml": ""}, [], ["cargo test"]),
                ({"package.json": '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}'}, [], []),
                ({"package.json": '{"scripts": {"typecheck": "tsc"}}', "pnpm-lock.yaml": ""},
                 ["pnpm install --frozen-lockfile"], ["pnpm run typecheck"]),
                ({"package.json": "no JSON"}, [], []), ({"package.json": "[]"}, [], []),
                ({"pytest.ini": "", "uv.lock": ""}, ["uv sync"], ["uv run pytest"]))):
            with self.subTest(files):
                path = self.session(f"r{number}", *files.items())
                self.assertEqual(discover.propose(path, "main"), {"setup": setup, "check": check})

    def test_missing_or_old_database(self):
        self.assertEqual(discover.known_roots(self.root / "none.db"), [])
        (self.root / "bad.db").write_bytes(b"x" * 2000)
        self.assertEqual(discover.known_roots(self.root / "bad.db"), [])


class BotPlanTests(BotBase):
    """The bot must not change code before the owner presses the button under the plan."""

    def setUp(self):
        super().setUp()
        origin = self.make_repo()
        for name, value in (("user.name", "t"), ("user.email", "t@t")):
            git(origin, "config", name, value)
        self.config = pipeline.Config(origin, "main", checks=(PASSES,))
        self.bot = self.make_plan_bot()

    def make_plan_bot(self):
        return telegram.Bot(self.api, self.store, [self.config], OWNER, clock=lambda: self.now, say=self.log.append,
                            talker_agents=lambda store, steps: self.talk, ask=self.ask)

    def send_form(self):
        self.push(text=BUG_FORM)
        self.bot.step()
        self.now += telegram.QUIET_SECONDS
        self.bot.step()

    def press_and_step(self, data, *results, **extra):
        self.ask.results = list(results)
        self.press(data, **extra)
        self.bot.step()

    def test_form_to_plan_to_build(self):
        self.ask.results = []
        self.send_form()
        self.assertEqual(self.ask.calls, [])
        self.assertIn("plan:1", json.dumps(self.state["sent"][-1][1]["reply_markup"]))
        self.press_and_step("plan:1", research(), plan(blocking=True))
        self.assertEqual(self.state["files"], 1)
        markup = [json.dumps(body["reply_markup"]) for name, body in self.state["sent"] if "reply_markup" in body][-1]
        self.assertNotIn("build:", markup)
        self.press_and_step("build:1")
        self.assertIn("câu hỏi chặn việc", self.texts()[-1])
        self.ask.results = [plan()]
        self.push(text="UTC+7", reply_to_message={"message_id": self.store.plan(1)["card"]})
        self.bot.step()
        self.assertFalse(any(call["write"] for call in self.ask.calls))
        self.press_and_step("build:2", edit(), sender=7)
        self.assertEqual(self.store.plan(2)["state"], "waiting")
        self.press_and_step("build:2", edit())
        self.assertIn("đã làm xong", self.texts()[-1])
        self.assertIn("push:2", json.dumps(self.state["sent"][-1][1]["reply_markup"]))

    def test_button_does_not_start_two_times_after_a_crash(self):
        self.ask.results = []
        self.send_form()
        self.press_and_step("plan:1", research(), plan())
        with self.assertRaises(KeyboardInterrupt):
            self.press_and_step("build:1", KeyboardInterrupt)
        self.store.move_plan(1, "waiting", "running")  # A power cut leaves this state.
        self.bot = self.make_plan_bot()
        self.bot.recover()
        self.ask.results = []
        self.bot.step()
        self.assertIn("bị ngắt", self.texts()[-1])
        self.assertEqual(self.store.plan(1)["state"], "waiting")

    def test_store_shows_the_current_step_to_the_app(self):
        self.ask.results = []
        self.send_form()
        seen = []
        self.ask.watch = lambda: seen.append(json.loads(self.store.get("work")))
        self.press_and_step("plan:1", research(), plan())
        self.assertEqual([(work["id"], work["step"]) for work in seen],
                         [("T-0001", "english"), ("T-0001", "research"), ("T-0001", "plan"), ("T-0001", "review")])
        self.assertEqual(self.store.get("work"), "")
        self.press_and_step("build:1", claude_cli.ClaudeError("limit"))
        self.assertEqual(seen[-1]["step"], "build")
        self.assertEqual(self.store.get("work"), "")

    def test_error_in_the_plan_step_keeps_the_task(self):
        self.ask.results = []
        self.send_form()
        self.press_and_step("plan:1", claude_cli.ClaudeError("limit"))
        self.assertIn("limit", self.texts()[-1])
        self.assertEqual(self.store.draft(1)["state"], "draft")


class AppOrderTests(BotPlanTests):
    """The window of the app gives the same orders as Telegram, also without a connection."""

    test_form_to_plan_to_build = test_button_does_not_start_two_times_after_a_crash = None
    test_store_shows_the_current_step_to_the_app = test_error_in_the_plan_step_keeps_the_task = None

    def order(self, do, number=0, task="T-0001", *results, **more):
        self.ask.results = list(results)
        self.bot.order(json.dumps({"id": "k", "do": do, "number": number, "task": task, **more}))
        reply = json.loads(self.store.get("replies"))[-1]
        return reply["result"], reply["number"]

    def test_all_steps_without_telegram(self):
        self.bot.api = None
        git(self.root, "init", "-q", "--bare", "remote")
        git(self.config.repo, "remote", "add", "origin", str(self.root / "remote"))
        self.assertEqual(self.order("add", note=BUG_FORM), ("done", 1))
        self.assertEqual(self.order("correct", 1, note="Chỉ sửa web"), ("done", 2))
        self.assertEqual(self.order("plan", 1), ("closed", 0))
        self.assertEqual(self.order("plan", 2, "T-0002", research(), plan(blocking=True))[0], "done")
        self.assertEqual(self.order("build", 1, "T-0002")[0], "answer_first")
        self.assertEqual(self.order("answer", 1, "T-0002", plan(), note="UTC+7")[0], "done")
        self.assertFalse(any(call["write"] for call in self.ask.calls))
        self.assertEqual(self.order("build", 2, "T-0002", edit())[0], "done")
        self.assertEqual(self.store.plan(2)["state"], "built")
        self.assertEqual(self.order("push", 2, "T-0002")[0], "done")
        self.assertEqual(self.store.plan(2)["state"], "pushed")

    def test_order_changes_the_card_on_the_phone(self):
        self.ask.results = []
        self.send_form()
        self.assertEqual(self.order("reject", 1)[0], "done")
        self.assertIn("ĐÃ BỎ", self.texts("editMessageText")[-1])
        self.assertEqual(self.order("plan", 1)[0], "closed")

    def test_build_ends_when_the_connection_breaks(self):
        self.ask.results = []
        self.send_form()
        self.press_and_step("plan:1", research(), plan())
        self.state["fail"] = {"sendMessage": 502, "editMessageText": 502}
        self.assertEqual(self.order("build", 1, "T-0001", edit())[0], "done")
        self.assertEqual(self.store.plan(1)["state"], "built")
        self.state["fail"] = {}
        self.bot.step()
        self.assertIn("đã làm xong", "".join(self.texts()))

    def test_plan_of_a_different_task_does_not_start(self):
        self.ask.results = []
        self.send_form()
        self.press_and_step("plan:1", research(), plan())
        self.assertEqual(self.order("build", 1, "T-0007")[0], "closed")
        self.assertEqual(self.order("forever", 1)[0], "closed")
        self.assertEqual(self.store.plan(1)["state"], "waiting")

    def test_error_and_a_line_that_is_not_an_order(self):
        self.ask.results = []
        self.send_form()
        self.assertEqual(self.order("plan", 1, "T-0001", claude_cli.ClaudeError("limit"))[0], "error")
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["detail"], "limit")
        for line in ("x", "[]", '{"id": 1}', '{"id": 1, "do": "plan", "number": "x"}'):
            self.bot.order(line)
        self.assertEqual(len(json.loads(self.store.get("replies"))), 1)
        self.assertEqual(len(self.log), 4)


class CommandLineTests(Base):
    def test_list_and_reject(self):
        self.store.add_item("x", None)
        pipeline.run(self.store, pipeline.Config(), FakeClaude(extraction()))
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with contextlib.redirect_stdout(out):
            self.assertEqual(intake.main(["--data", str(self.store.folder), "reject", "1"]), 0)
            self.assertEqual(intake.main(["--data", str(self.store.folder), "list", "--state", "draft"]), 0)
        out.flush()
        text = out.buffer.getvalue().decode()
        self.assertIn("Rejected.", text)
        self.assertIn("Report the state", text)
        self.assertNotIn("Fix the clock", text)

    def service(self, settings=None):
        folder = self.store.folder
        if settings is not None:
            (folder / "bot.json").write_text(json.dumps(settings), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            code = intake.service(self.store, folder)
        return code, self.store.get("error")

    def test_service_never_asks_and_says_what_is_missing(self):
        self.assertEqual(self.service()[0], intake.NOT_READY)
        for settings, words in [({"repo": "/does/not/exist"}, "repo is not a folder"), ({"token": "x"}, "unknown name"),
                                ({"repo": ".", "check": "npm test"}, "list of texts"),
                                ({"repos": {}}, "an object for each"), ({"repos": {"a:b": {"repo": "."}}}, "only letters"),
                                ({"repos": {"a": {"repo": "/no"}}}, "repo is not a folder"),
                                ({"repo": ".", "agents": {"plan": ["gpt"]}}, "agents, plan"),
                                ({"repo": ".", "agents": {"push": ["opus"]}}, "unknown step"),
                                ({"repo": ".", "when": {"src/*": "npm test"}}, "list of commands"),
                                ({"repo": ".", "browser": {"start": "x", "url": "https://example.com"}}, "on this computer")]:
            code, error = self.service(settings)
            self.assertEqual(code, intake.NOT_READY)
            self.assertIn(words, error)

    def test_service_reads_the_options_and_shows_a_crash(self):
        example = json.loads((INTAKE / "bot.example.json").read_text(encoding="utf-8"))
        (self.store.folder / "telegram.json").write_text('{"token": "SECRET", "owner": 42}', encoding="utf-8")
        with mock.patch.object(telegram, "Bot") as bot, mock.patch.object(intake.threading, "Thread"):
            bot.return_value.forever.side_effect = ValueError("private text")
            with self.assertRaises(ValueError):
                one = {**example["repos"]["my-repository"], "repo": ".", "check": ["npm test"]}
                self.service({**example, "repos": {"web": one, "server": {"repo": "."}}, "form_url": "https://x"})
        config, other = bot.call_args.args[2]
        self.assertEqual((config.name, other.name, other.checks), ("web", "server", ()))
        self.assertEqual((config.checks, config.ref, bot.call_args.kwargs["form_url"]),
                         (("npm test",), "origin/main", "https://x"))
        self.assertIn("ValueError", self.store.get("error"))
        self.assertNotIn("private", self.store.get("error"))
        self.assertTrue(float(self.store.get("alive", "0")) > 0)

    def test_service_works_without_telegram_until_the_owner_connects_it(self):
        self.store.add_item("x", None)
        numbers, _ = pipeline.run(self.store, pipeline.Config(), FakeClaude(extraction()))
        (self.store.folder / "bot.json").write_text('{"repo": "."}', encoding="utf-8")
        events, pairs = queue.Queue(), self.store.folder / "telegram.json"
        orders = [{"id": "a", "do": "reject", "number": numbers[0], "task": "T-0001"},
                  {"id": "b", "do": "reject", "number": numbers[0], "task": "T-0001"}]
        for order in orders:
            events.put(("order", json.dumps(order)))
        made = []

        def bot(api, *args, _make=telegram.Bot, **options):
            made.append(api)
            if api is None:
                bot = _make(api, *args, **options)
                order = bot.order
                bot.order = lambda line: (order(line), pairs.write_text('{"token": "SECRET", "owner": 42}'))
                return bot
            return mock.Mock()

        # On Windows, the thread of `_beat` keeps the database open, and the test cannot delete its folder.
        with mock.patch.object(telegram, "Bot", bot), mock.patch.object(intake, "_beat"):
            self.assertEqual(intake.service(self.store, self.store.folder, events), 0)
        self.assertEqual(self.store.draft(1)["state"], "rejected")
        self.assertEqual([made[0], type(made[1])], [None, telegram.Api])
        self.assertEqual(self.store.get("telegram"), "on")
        self.assertEqual(events.qsize(), 1, "the next bot does the other order")

    def test_orders_come_from_the_input_and_child_programs_do_not_get_them(self):
        code = ("import pathlib, subprocess, sys; sys.path.insert(0, sys.argv[1]); import intake\n"
                "events = intake.app_orders(pathlib.Path(sys.argv[2]))\n"
                "child = subprocess.run([sys.executable, '-c', 'import sys; print(len(sys.stdin.read()))'], stdout=-1)\n"
                "print(events.get(timeout=20)[1].strip(), child.stdout.decode().strip())")
        done = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", code, str(INTAKE), str(self.store.folder)], input='{"note": "giờ"}\n'.encode(),
                              capture_output=True, timeout=60)
        self.assertEqual(done.stdout.decode().strip(), '{"note": "giờ"} 0', done.stderr.decode())


if __name__ == "__main__":
    unittest.main()
