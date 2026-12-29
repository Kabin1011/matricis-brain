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
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

INTAKE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INTAKE))

import agents  # noqa: E402
import board  # noqa: E402
import cards  # noqa: E402
import combine  # noqa: E402
import claude_cli  # noqa: E402
import codex_cli  # noqa: E402
import discover  # noqa: E402
import english  # noqa: E402
import forms  # noqa: E402
import handoff  # noqa: E402
import intake  # noqa: E402
import model  # noqa: E402
import pipeline  # noqa: E402
import questions  # noqa: E402
import repeats  # noqa: E402
import repo  # noqa: E402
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


def revised(title="Fix the clock", **extra):
    """The answer of the model to a note of the owner: one draft."""
    return {"messages": [], "drafts": [draft(title, **{"questions": [], **extra})]}


def package(form, *files, name="form.txt"):
    """Make the same ZIP file as the page of the forms."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for title, content in [(name, form), *files]:
            archive.writestr(title, content)
    return data.getvalue()


# An old form with Vietnamese labels. The program still reads it.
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


ENGLISH = {"Đồng hồ bị trễ": "The clock is late", "Giờ mới": "The new time"}


def in_quotes(text):
    """Stand in for a translation: a line that is not in English becomes a quote."""
    if text in ENGLISH:
        return ENGLISH[text]
    return "\n".join(f'"{line}"' if english.is_foreign(line) else line for line in text.splitlines())


class FakeClaude:
    """It gives prepared results and records the calls."""

    def __init__(self, *results):
        self.results, self.calls = list(results), []
        self.same, self.compared = [], []
        self.watch = lambda: None
        self.wrote, self.write_english, self.unclear = [], in_quotes, []

    def work(self, scope):
        return contextlib.nullcontext()

    def __call__(self, system, text, pictures, schema, *, step, folder=None, timeout=0, reach=None):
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
        self.calls.append({"text": text, "pictures": pictures, "folder": folder, "reach": reach, "system": system, "step": step})
        result = self.results.pop(0)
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
        self.assertEqual(forms.draft(form, "f1")["missing"], ["Actual result"])

    def test_two_forms_and_decomposed_letters(self):
        text = unicodedata.normalize("NFD", BUG_FORM + "\n\nđề xuất thay đổi\nTóm tắt: Thêm nút")
        self.assertEqual([form["kind"] for form in forms.parse(text)[0]], ["bug", "change"])

    def test_form_with_english_labels(self):
        old = forms.parse(BUG_FORM)[0][0]
        new = forms.parse(f"[{forms.HEADER['bug']}]\n{forms.write(old)}".replace("\nBấm", "\n  Bấm").replace("\nGhi chú", "\n  Ghi chú"))[0][0]
        self.assertIn("Actual result: Giờ cũ", forms.write(old))
        self.assertEqual(new, old)
        for kind, fields in forms.FIELDS.items():
            for text in [forms.HEADER[kind], *(part for field in fields for part in (field.label, field.hint, *field.options))]:
                self.assertEqual(english.faults(text), [], text)

    def test_package_of_the_page(self):
        text, files = forms.unpack(package(BUG_FORM, ("ảnh.png", PNG), ("a/../b.log", b"x")))
        self.assertEqual((forms.parse(text)[0][0]["values"]["actual"], files), ("Giờ cũ", [("ảnh.png", PNG), ("b.log", b"x")]))
        for data in (b"PK", package("no form"), package(BUG_FORM, ("a.bin", bytes(forms.MOST_BYTES))), package(b"\xff")):
            self.assertIsNone(forms.unpack(data))

    def test_page_has_colors_on_an_old_phone(self):
        page = re.sub(r"/\*.*?\*/", "", forms.page(), flags=re.S)
        for new in ("light-dark(", "color-mix(", "oklch(", "@layer", ":has("):
            self.assertNotIn(new, page)

    def test_page_has_the_fields(self):
        page = forms.page()
        for slot in ("/*FORMS*/null", "/*FORMJS*/"):
            self.assertNotIn(slot, page)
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

    def test_line_counter_stays_in_the_folder(self):
        count = repo.line_counter(self.make_repo())
        self.assertEqual(count("src/clock.py"), 2)
        self.assertIsNone(count("../data/intake.db"))


class PipelineTests(Base):
    def test_full_run_does_not_read_the_code(self):
        self.store.add_item("", PNG)
        self.store.add_item("đồng hồ bị trễ", None)
        ask = FakeClaude(extraction())
        numbers, warnings = pipeline.run(self.store, pipeline.Config(self.make_repo(), "main"), ask)
        self.assertEqual((len(numbers), warnings), (2, []))
        self.assertEqual(self.store.waiting(), [])
        self.assertEqual([(call["folder"], call["pictures"]) for call in ask.calls], [(None, [PNG])])
        self.assertEqual(self.store.draft(numbers[0])["quotes"], ["đồng hồ bị trễ"])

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

    def test_form_needs_only_a_translation(self):
        self.store.add_item("", PNG)
        self.store.add_item(BUG_FORM, None)
        ask = FakeClaude()
        numbers, warnings = pipeline.run(self.store, pipeline.Config(self.make_repo(), "main"), ask)
        self.assertEqual((ask.calls, len(numbers), warnings), ([], 1, []))
        row = self.store.draft(numbers[0])["draft"]
        self.assertEqual((row["title"], row["done_when"], row["pictures"]), ("The clock is late", ["The new time"], [1]))
        self.assertIn("Time of the problem: 2026-12-23 08:55", row["what"])
        self.assertIn("Page or link: https://example.com/clock", row["what"])
        self.assertIn("Summary: Đồng hồ bị trễ", self.store.draft(numbers[0])["quotes"][0], "the first words stay")
        self.assertNotIn("https://example.com/clock", json.dumps(ask.wrote), "a link needs no translation")

    def test_task_stays_when_the_translation_fails(self):
        self.store.add_item(BUG_FORM, None)
        ask = FakeClaude()
        ask.write_english = mock.Mock(side_effect=claude_cli.ClaudeError("limit"))
        [number], [warning] = pipeline.run(self.store, pipeline.Config(), ask)
        self.assertIn("not in English yet", warning)
        self.assertNotIn("in_english", self.store.draft(number)["draft"])
        ask.write_english = in_quotes
        new = self.store.draft(pipeline.revise(self.store, pipeline.Config(), number, "Actual result: 08:00", ask))["draft"]
        self.assertTrue(new["in_english"])

    def test_draft_of_a_chat_with_a_language_fault_is_repaired(self):
        self.store.add_item("đồng hồ bị trễ", None)
        ask = FakeClaude({"messages": [message(1, "đồng hồ bị trễ")], "drafts": [draft(what="The clock should be đúng.")]})
        ask.write_english = lambda text: "The clock must be correct." if "should" in text else text
        [number], _ = pipeline.run(self.store, pipeline.Config(), ask)
        self.assertEqual((self.store.draft(number)["draft"]["what"], len(ask.wrote)), ("The clock must be correct.", 1))

    def test_files_go_to_the_form_before_them(self):
        change = "[CHANGE PROPOSAL]\nSummary: Add a button"
        for text, picture, files in (("", PNG, ()), (BUG_FORM, None, [("a.pdf", b"1")]), ("xem file\n[b.log]\nnhiều dòng", None, [("b.log", b"2")]),
                                     (change, None, ()), ("[c.docx]", None, [("c.docx", b"3")])):
            self.store.add_item(text, picture, files=files)
        ask = FakeClaude()
        numbers, warnings = pipeline.run(self.store, pipeline.Config(), ask)
        self.assertEqual((ask.calls, len(warnings)), ([], 1))
        self.assertTrue(warnings[0].startswith("Your note: xem file ("), warnings)
        rows = [self.store.draft(number) for number in numbers]
        self.assertEqual([[name for name, _ in self.store.files_of([row])] for row in rows], [["a.pdf", "b.log"], ["c.docx"]])
        self.assertEqual(self.store.count_attached(numbers[0]), (1, 2))

    def test_form_with_an_empty_field_waits_for_the_answer(self):
        self.store.add_item(BUG_FORM.replace("Giờ cũ", ""), PNG)
        config, ask = pipeline.Config(self.make_repo(), "main"), FakeClaude()
        numbers, _ = pipeline.run(self.store, config, ask)
        self.assertFalse(handoff.open_task(self.store, config, numbers[0], ask, start=self.fail))
        self.assertEqual(pipeline.questions(self.store, 1), ["Actual result:"])
        with self.assertRaisesRegex(forms.FormError, "Actual result"):
            pipeline.revise(self.store, config, numbers[0], "ok", ask)
        new = pipeline.revise(self.store, config, numbers[0], "Kết quả nhìn thấy: Giờ cũ", ask)
        self.assertIn("Actual result: Giờ cũ", self.store.draft(new)["quotes"][0])
        self.assertEqual([[item["text"] for item in call] for call in ask.wrote[1:]], [["Giờ cũ"]], "only the new value needs a translation")
        self.assertEqual(self.store.draft(new)["draft"]["title"], "The clock is late")
        noted = pipeline.revise(self.store, config, new, "chỉ sửa trên mobile", ask)
        self.assertEqual(self.store.draft(noted)["draft"]["notes"], ["chỉ sửa trên mobile"])
        self.assertEqual((ask.calls, len(ask.wrote)), ([], 2))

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
        with self.assertRaises(claude_cli.ClaudeError):
            pipeline.run(self.store, config, FakeClaude(claude_cli.ClaudeError("limit")))
        self.assertEqual((len(self.store.waiting()), self.store.drafts()), (1, []))

    def test_revise_closes_the_old_version(self):
        self.store.add_item("x", None)
        config = pipeline.Config(self.make_repo(), "main")
        numbers, _ = pipeline.run(self.store, config, FakeClaude(extraction()))
        ask = FakeClaude(revised())
        new = pipeline.revise(self.store, config, numbers[0], "chỉ sửa trên mobile", ask)
        self.assertIn("chỉ sửa trên mobile", ask.calls[0]["text"])
        self.assertEqual(self.store.draft(numbers[0])["state"], "replaced")
        self.assertEqual(self.store.draft(new)["quotes"], ["đồng hồ bị trễ"])
        self.assertEqual(self.store.draft(new)["draft"]["notes"], ["chỉ sửa trên mobile"], "the session gets the exact words")
        self.assertFalse(self.store.decide(numbers[0], "rejected"))

    def test_questions_skip_rejected_drafts(self):
        self.store.add_item("x", None)
        numbers, _ = pipeline.run(self.store, pipeline.Config(), FakeClaude(extraction()))
        self.store.decide(numbers[0], "rejected")
        self.assertEqual(len(pipeline.questions(self.store, 1)), 1)


def match(key, same_as, certain=True, adds=("bấm hai lần",)):
    return {"key": key, "same_as": same_as, "certain": certain, "reason": "Cùng đồng hồ.", "adds": list(adds)}


class EnglishTests(unittest.TestCase):
    """The session gets the task in one language."""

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


class HandoffTests(Base):
    """A normal session of Claude Code gets the task. No test opens a real session."""

    WORDS = {"Đồng hồ bị trễ": "The clock is late", "Giờ mới": "The new time", "Dùng giờ mới": "Use the new time."}

    def setUp(self):
        super().setUp()
        self.config = pipeline.Config(self.make_repo(), "main", name="web")
        self.ask = FakeClaude()
        self.ask.write_english = lambda text: self.WORDS.get(text) or in_quotes(text)
        self.started = []
        found = mock.patch.object(claude_cli, "find_claude", return_value="claude")
        found.start()
        self.addCleanup(found.stop)

    def add(self, text=BUG_FORM, picture=PNG, *results):
        self.store.add_item(text, picture)
        return pipeline.run(self.store, self.config, FakeClaude(*results))[0][0]

    def open(self, number=1, start=None):
        def run(command, folder, session=""):
            self.started.append((command, folder, session))
            if start:
                start(session)
            return session or f"session-{len(self.started)}"
        return handoff.open_task(self.store, self.config, number, self.ask, start=run)

    def test_session_is_a_normal_one_and_gets_the_whole_task(self):
        self.add()
        self.assertTrue(self.open())
        [(command, place, _)] = self.started
        folder = self.store.folder / "tasks" / "T-0001"
        name = "T-0001 The clock is late"
        self.assertEqual(command[:8], ["claude", "--bg", "--allowedTools", f"{handoff.read_rule(folder)},Edit({handoff._place(folder / 'work.json')})",
                                       "--name", name, "--remote-control", name])
        row, text = self.store.draft(1), command[-1]
        self.assertEqual((command[8:-1], place), (["--settings", str(folder / "settings.json"), *handoff._stages("small", folder), "--permission-mode", "plan"], self.config.repo))
        self.assertEqual(row["draft"]["session"], "session-1", "the id comes from Claude Code")
        self.assertEqual((row["state"], (folder / "task.md").read_text(encoding="utf-8")), ("working", text))
        for part in ("# The clock is late", "- The new time", "> Summary: Đồng hồ bị trễ", "Words of the requester"):
            self.assertIn(part, text)
        self.assertEqual((folder / "1.png").read_bytes(), PNG)
        self.assertIn(str(folder / "1.png"), text)
        self.assertNotIn("Giờ mới", text.split("## Words of the requester")[0])
        self.assertEqual((self.ask.calls, self.ask.wrote), ([], []), "the intake translated the task already")

    def test_session_gets_the_files_with_safe_names(self):
        self.store.add_item(BUG_FORM, None, files=[("CLAUDE.md", b"1"), ("..\\báo cáo: 1.pdf", b"2")])
        [number], _ = pipeline.run(self.store, self.config, FakeClaude())
        self.open(number)
        folder = self.store.folder / "tasks" / "T-0001"
        self.assertEqual(sorted(path.name for path in folder.glob("file-*")), ["file-1-CLAUDE.md", "file-2-.._báo_cáo_1.pdf"])
        self.assertIn(f"- File of the requester: {folder / 'file-1-CLAUDE.md'}", self.started[0][0][-1])

    def test_the_size_selects_the_model_and_the_subagents(self):
        folder = Path("/tasks/T-0001")
        small, large = handoff._stages("small", folder), handoff._stages("large", folder)
        self.assertEqual((small[1], large[1], "--agents" in small), ("sonnet", "opus", False))
        self.assertEqual(handoff._stages("medium", folder), ["--model", "opus", *small[2:]])
        agents = json.loads(large[large.index("--agents") + 1])
        for name in agents:
            self.assertIn(f"`{name}`", large[-1])
            self.assertNotIn(name, small[-1])
        for rules in (small[-1], large[-1]):
            self.assertNotRegex(rules, r"[{}]")
            self.assertIn("Change no file before I approve it", rules)
            self.assertIn("Do not push, and do not change production or its data, before I agree", rules)
            self.assertIn(str(folder / "work.json"), rules)
        self.assertEqual([model.size({"done_when": ["x"] * n}) for n in (0, model.LARGE - 1, model.LARGE)], ["small", "small", "large"])
        self.assertEqual([model.size({"done_when": ["x"] * n, "important": True}) for n in (1, model.LARGE)], ["medium", "large"])

    def test_the_answers_of_a_form_make_a_task_important(self):
        self.add()
        self.add(BUG_FORM.replace("Mức độ: Lỗi nhỏ", "Mức độ: Không dùng được"))
        self.assertEqual([row["draft"]["size"] for row in self.store.open_drafts()], ["small", "medium"])
        # A note makes a new version, and the model reads the importance again.
        number = self.add("chat", None, extraction())
        note = "Việc này quan trọng"
        new = pipeline.revise(self.store, self.config, number, note, FakeClaude(revised(important=True)))
        self.assertEqual(self.store.draft(new)["draft"]["size"], "medium")

    def set_size(self, size):
        with self.store.db:
            self.store.db.execute("UPDATE draft SET body=json_set(body,'$.size',?) WHERE id=1", (size,))

    def test_a_session_keeps_its_model(self):
        self.add()
        self.assertEqual(self.store.draft(1)["draft"]["size"], "small")
        self.set_size("large")
        self.open()
        self.open()
        for command, *_ in self.started:
            self.assertEqual(command[command.index("--model") + 1], "opus")
        self.assertNotIn("--permission-mode", self.started[1][0], "the owner can have approved the plan already")
        with self.store.db:
            self.store.db.execute("UPDATE draft SET body=json_remove(body,'$.size')")
        self.open()
        self.assertNotIn("--model", self.started[2][0])

    def test_a_task_of_an_older_version_gets_a_size(self):
        self.add()
        with self.store.db:
            self.store.db.execute("UPDATE draft SET body=json_set(json_remove(body,'$.size'),'$.done_when',json(?))", (json.dumps(["x"] * model.LARGE),))
        again = Store(self.store.folder)
        self.addCleanup(again.close)
        self.assertEqual(again.draft(1)["draft"]["size"], "large")
        for size, kept in (("S", "large"), ("medium", "medium")):  # "S" is a size of the plans before D-043.
            self.set_size(size)
            Store(self.store.folder).close()
            self.assertEqual(again.draft(1)["draft"]["size"], kept)

    def test_owner_can_answer_the_session_in_the_app(self):
        self.add()
        hook = self.store.folder / "matricis-hook.exe"
        hook.write_bytes(b"")
        with mock.patch.object(handoff, "HOOK", hook):
            self.open()
            self.open()
        path = self.store.folder / "tasks" / "T-0001" / "settings.json"
        for command, *_ in self.started:  # A new session, and the same session again.
            self.assertEqual(command[8:10], ["--settings", str(path)])
        settings = json.loads(path.read_text(encoding="utf-8"))
        [group] = settings["hooks"]["PermissionRequest"]
        self.assertEqual((group["matcher"], group["hooks"][0]["command"]), ("*", f'"{hook.as_posix()}" claude_code ask "claude"'))
        for event in ("Stop", "StopFailure", "SessionStart"):  # An idle session must get the messages of the owner.
            self.assertTrue(settings["hooks"][event][0]["hooks"][0]["asyncRewake"])
        self.assertIn("Bash(git push *)", settings["permissions"]["ask"])
        self.assertEqual(settings["worktree"], {"bgIsolation": "none"}, "the session works in the folder of the owner")

    def test_the_rule_to_read_the_files_has_the_form_of_claude_code(self):
        self.assertEqual(handoff.read_rule(PurePosixPath("/home/me/T-0001")), "Read(//home/me/T-0001/**)")
        self.assertEqual(handoff.read_rule(PureWindowsPath(r"C:\Users\me\T-0001")), "Read(//c/Users/me/T-0001/**)")

    def test_answers_open_questions_and_repeats_are_in_the_text(self):
        number = self.add("chat", None, {**extraction(), "drafts": [
            draft(questions=[{"text": text, "blocking": True} for text in ("Giờ nào?", "Which page?")])]})
        self.store.add_item(BUG_FORM, None)
        self.ask.same = [match("N1", "T-0001")]
        pipeline.run(self.store, self.config, self.ask)
        note = questions.NOTE + "Question: Giờ nào?\nAnswer: Dùng giờ mới"
        new = pipeline.revise(self.store, self.config, number, note, FakeClaude())
        self.assertTrue(self.open(new))
        text = self.started[0][0][-1]
        for part in ("Question: Giờ nào?", "Answer: Dùng giờ mới", "(important) Which page?",
                     "The same request came again as T-0002", "bấm hai lần"):
            self.assertIn(part, text)
        self.assertNotIn("The owner answered open questions", text, "these words are for the bot")
        self.assertNotIn("(important) Giờ nào?", text)
        self.assertNotIn("can also change this folder", text)

    def test_session_knows_the_other_task_in_the_same_folder(self):
        first = self.add("chat", None, extraction())
        second = self.add("chat", None, extraction())
        self.open(first)
        self.open(second)
        self.assertIn("- T-0001 can also change this folder now. Ask me if you must use a git worktree.", self.started[1][0][-1])

    def test_second_press_opens_the_same_session(self):
        self.add()
        self.open()
        session = self.store.draft(1)["draft"]["session"]
        self.open()
        self.assertEqual(self.started[1][2], session)
        self.assertEqual(self.ask.wrote, [], "no second translation")

        def lost(session):
            if session:
                raise handoff.Lost("lost")
        self.open(start=lost)
        self.assertEqual(self.started[-1][0][-3:-1], ["--permission-mode", "plan"])
        self.assertNotEqual(self.store.draft(1)["draft"]["session"], session)

    def test_a_closed_task_opens_the_same_session_again(self):
        self.add()
        self.open()
        session = self.store.draft(1)["draft"]["session"]
        for state in board.CLOSED:
            self.store.decide(1, state)
            self.assertIn("open:1", str(cards.buttons(self.store.draft(1))))
            with self.assertRaises(claude_cli.ClaudeError):
                self.open(start=mock.Mock(side_effect=claude_cli.ClaudeError("no session")))
            self.assertEqual(self.store.draft(1)["state"], state)
            # The session of a closed task stops, so the task is open before the session.
            self.assertTrue(self.open(start=lambda _: self.assertEqual(self.store.draft(1)["state"], "working")))
            self.assertEqual(self.started[-1][2], session)
            self.assertEqual(self.store.draft(1)["state"], "working")

    def test_task_does_not_change_when_the_session_does_not_start(self):
        self.add()
        with self.assertRaises(claude_cli.ClaudeError):
            self.open(start=mock.Mock(side_effect=claude_cli.ClaudeError("not trusted")))
        self.assertEqual(self.store.draft(1)["state"], "draft")
        self.store.decide(1, "rejected")
        self.assertFalse(self.open())
        with self.assertRaises(repo.RepoError):
            handoff.open_task(self.store, pipeline.Config(), self.add(), self.ask, start=self.fail)

    def test_long_task_is_given_as_a_file(self):
        self.add("chat", None, {"messages": [message(1, "x" * 30_000)], "drafts": [draft()]})
        self.open()
        text = self.started[0][0][-1]
        self.assertLess(len(text), 2000)
        self.assertIn(str(self.store.folder / "tasks" / "T-0001" / "task.md"), text)

    def old_plan(self, state="waiting", **more):
        """Keep a plan as an older version did."""
        number = self.add()
        self.store.decide(number, "approved")
        body = {"task": {"notes": ["Use the new time."]}, "words_before_translation": {"notes": ["Dùng giờ mới"]}, "branch": "matricis/t-0001",
                "plan": {"questions": [{"text": "Múi giờ nào?", "blocking": True, "options": ["Sydney"]}]}, **more}
        with self.store.db:
            self.store.db.execute("INSERT INTO plan(id,draft,state,body,changed) VALUES(7,?,?,?,0)", (number, state, json.dumps(body)))
        (self.store.folder / "plans").mkdir()
        (self.store.folder / "plans" / "T-0001-plan-7.md").write_text("old plan")

    def test_task_with_an_old_plan_opens_again_with_its_answers(self):
        self.old_plan("built", result={"commit": "0123456789ab"})
        questions.give(self.store, "p7", 0, questions.OPTION, "Sydney")
        self.store.set("held", json.dumps([{"id": "build:7"}, {"id": "read:0"}]))
        self.assertEqual(handoff.adopt_plans(self.store), [1])
        self.assertEqual(handoff.adopt_plans(self.store), [])
        row = self.store.draft(1)
        self.assertEqual((row["state"], row["draft"]["questions"][0]["text"], row["draft"]["notes"]), ("draft", "Múi giờ nào?", ["Dùng giờ mới"]))
        self.assertEqual(questions.given(self.store, "d1")[0]["text"], "Sydney")
        self.assertEqual(json.loads(self.store.get("held")), [{"id": "read:0"}])
        (self.store.folder / "work" / "T-0001").mkdir(parents=True)
        self.open()
        text = self.started[0][0][-1]
        self.assertIn("commit 01234567 on branch matricis/t-0001", text)
        self.assertEqual((self.store.folder / "tasks" / "T-0001" / "earlier-plan.md").read_text(), "old plan")


FAKE_CLAUDE = """#!%s
import json, pathlib, sys
folder = pathlib.Path(__file__).parent
state, args = json.loads((folder / "jobs.json").read_text()), sys.argv[1:]
jobs, code = state["jobs"], 0
with open(folder / "calls.txt", "a") as calls:
    calls.write(json.dumps(args) + "\\n")
if args[0] == "agents":
    for job in jobs:  # A session needs some time to stop.
        if job.get("stops"):
            job["stops"] -= 1
            if not job["stops"]:
                job["pid"] = None
    print("A line of a different program.")
    print(json.dumps(jobs))
elif args[0] == "stop":
    job = next((job for job in jobs if job["sessionId"] == args[1]), None)
    if job is None or state.get("late"):  # Claude Code does not know a new session at once.
        state["late"] = state.get("late", 0) - 1
        code = "No session matching"
    else:
        job.setdefault("stops", 2)
elif args[0] == "respawn":
    next(job for job in jobs if job["id"] == args[1])["pid"] = 8
elif args[0] == "rm":
    jobs[:] = [job for job in jobs if job["id"] != args[1]]
elif state.get("refuse"):
    print(state["refuse"], file=sys.stderr)
    sys.exit(1)
else:
    session = args[args.index("--resume") + 1] if "--resume" in args else ""
    new = session if session and not state.get("window") else f"{len(jobs):08x}-0000"
    jobs[:] = [job for job in jobs if job["sessionId"] != new]
    jobs.append({"id": new[:8], "sessionId": new, "kind": "background", "pid": 7, "status": "idle"})
    print(f"backgrounded \\u00b7 {new[:8]} \\u00b7 name\\n  claude agents")
(folder / "jobs.json").write_text(json.dumps(state))
sys.exit(code)
""" % sys.executable


@unittest.skipIf(os.name == "nt", "The stand-in for Claude Code is a script. tools/flow_trial.py uses the real program on Windows.")
class BackgroundTests(unittest.TestCase):
    """The commands for a session in the background, with a program that behaves as Claude Code 2.1.358."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.claude = self.folder / "claude"
        self.claude.write_text(FAKE_CLAUDE, encoding="utf-8")
        self.claude.chmod(0o755)
        self.set(jobs=[])
        self.saved = self.folder / "projects" / "repo"
        self.saved.mkdir(parents=True)
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.folder), "PYTHONUTF8": "1"})
        patch.start()
        self.addCleanup(patch.stop)

    def set(self, **state):
        (self.folder / "jobs.json").write_text(json.dumps(state))

    def jobs(self):
        return json.loads((self.folder / "jobs.json").read_text())["jobs"]

    def start(self, session=""):
        """Return the id, and the commands without the lists of sessions."""
        calls = self.folder / "calls.txt"
        calls.write_text("")
        new = handoff._start([str(self.claude), "--bg", "--settings", "s.json"], self.folder, session)
        return new, [call for call in map(json.loads, calls.read_text().splitlines()) if call[0] != "agents"]

    def test_a_new_session_and_the_same_session_again(self):
        session, calls = self.start()
        self.assertEqual((session, calls), ("00000000-0000", [["--bg", "--settings", "s.json"]]))
        with self.assertRaises(handoff.Lost):
            self.start(session)
        (self.saved / f"{session}.jsonl").write_text("")
        # `--resume` makes a copy of a session that runs.
        self.assertEqual(self.start(session), (session, [["respawn", "00000000"]]))
        self.assertEqual([job["pid"] for job in self.jobs()], [8])

    def test_a_session_from_a_window_of_an_older_version(self):
        old = "01d00000-1"
        (self.saved / f"{old}.jsonl").write_text("")
        with mock.patch.object(handoff.time, "sleep"):
            self.set(jobs=[], window=True, late=3)
            with self.assertRaisesRegex(claude_cli.ClaudeError, "Close that window"):
                self.start(old)
            self.assertEqual(self.jobs(), [], "no copy stays")
        self.set(jobs=[])
        self.assertEqual(self.start(old), (old, [["--bg", "--settings", "s.json", "--resume", old]]))

    def test_a_session_that_stopped_starts_again(self):
        with mock.patch.object(claude_cli, "find_claude", return_value=str(self.claude)):
            job = {"id": "00000001", "sessionId": "00000001-1", "kind": "background", "pid": 7}
            self.set(jobs=[job])
            self.assertFalse(handoff.wake(self.folder, "00000001-1"), "it runs")
            self.assertFalse(handoff.wake(self.folder, "00000002-1"), "it is not from the background")
            self.set(jobs=[{**job, "pid": None}])
            self.assertTrue(handoff.wake(self.folder, "00000001-1"))
            self.assertEqual(self.jobs()[0]["pid"], 8)

    def test_an_error_has_the_words_of_claude_code(self):
        self.set(jobs=[], refuse="Workspace not trusted. Run `claude` one time.")
        with self.assertRaisesRegex(claude_cli.ClaudeError, "Workspace not trusted"):
            self.start()
        with self.assertRaisesRegex(claude_cli.ClaudeError, "in time"):
            handoff._run([sys.executable, "-c", "import time; time.sleep(9)"], self.folder, 0.2)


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

    def test_certain_repeat_is_joined(self):
        config = pipeline.Config(self.make_repo(), "main")
        self.read("x", extraction())
        numbers, _ = self.read("y", extraction(), same=[match("N1", "T-0001")], config=config)
        self.assertEqual(self.states(), ["draft", "draft", "duplicate", "draft"])
        self.assertEqual(numbers, [3, 4])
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

    def test_two_tasks_in_a_session_are_only_reported(self):
        self.read("x", extraction())
        for number in (1, 2):
            self.store.start_work(number, "s", "small")
        self.ask.same = [match("T-0002", "T-0001")]
        self.assertEqual(self.compare(), ([], [], 1))
        self.assertEqual(self.states(), ["working"] * 2)

    def test_task_in_a_session_stays_and_an_older_draft_joins_it(self):
        self.read("x", extraction())
        self.read(BUG_FORM)
        self.store.start_work(3, "s", "small")
        self.ask.same = [match("T-0001", "T-0003")]
        self.assertEqual(self.compare(), ([1], [], 0))
        self.assertEqual(self.states(), ["duplicate", "draft", "working"])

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

class CombineTests(Base):
    """The owner puts small tasks into one, so that one session does all of them."""

    def setUp(self):
        super().setUp()
        items = [self.store.add_item("sửa lỗi UI", PNG), self.store.add_item("", PNG)]
        def ask(text):
            return {"text": text, "blocking": False}
        self.store.add_batch(items, "", [], [], [], [
            (draft("Fix the name", what="The name is cut.", done_when=["The name shows."], questions=[ask("a?")], in_english=True,
                   english_faults=[], unclear=[]), ["[the name]"]),
            (draft("Fix the button", what="The button is too wide.", why="It looks bad.", done_when=["The button is small.", "The name shows."],
                   questions=[ask("b?"), ask("c?")], important=True, in_english=True, english_faults=[], unclear=["x"]), ["[the button]"]),
            (draft("Fix the line", what="The line starts with a dot.", done_when=["No dot."], questions=[], in_english=True,
                   english_faults=[], unclear=[]), ["[the line]"])])

    def states(self):
        return [row["state"] for row in self.store.drafts() if row["state"] != "replaced"]

    def test_one_task_has_the_work_of_all(self):
        questions.give(self.store, "d1", 0, questions.OWN, "one")
        questions.give(self.store, "d2", 1, questions.OWN, "three")
        number, refused = combine.combine(self.store, 1, [2, 3])
        row = self.store.draft(number)
        self.assertEqual((refused, row["id"], row["draft"]["title"], row["draft"]["size"]), ("", "T-0001", "Fix the name (+2)", "medium"))
        for words in ("The name is cut.", "Fix the button\nThe button is too wide.\nReason: It looks bad.", "The line starts with a dot."):
            self.assertIn(words, row["draft"]["what"])
        self.assertEqual(row["draft"]["done_when"], ["The name shows.", "The button is small.", "No dot."])
        self.assertEqual([item["text"] for item in row["draft"]["questions"]], ["a?", "b?", "c?"])
        self.assertEqual({at: answer["text"] for at, answer in questions.given(self.store, f"d{number}").items()}, {0: "one", 2: "three"})
        self.assertEqual([row["number"] for row in self.store.open_drafts()], [number])
        self.assertFalse(self.store.not_compared(), "no new call of a model")

    def test_one_session_gets_everything(self):
        number, _ = combine.combine(self.store, 1, [2, 3])
        started = []
        ask = FakeClaude()
        with mock.patch.object(claude_cli, "find_claude", return_value="claude"):
            handoff.open_task(self.store, pipeline.Config(self.store.folder), number, ask,
                              start=lambda command, folder: started.append(command) or "session")
        self.assertEqual(len(started), 1)
        text = started[0][-1]
        for words in ("No dot.", "The button is small.", "Words of the requester for T-0002, which is a part of this task", "[the line]"):
            self.assertIn(words, text)
        self.assertNotIn("came again", text)
        self.assertEqual(text.count("Picture of the chat"), 2)
        self.assertEqual((ask.wrote, self.states()), ([], ["duplicate", "duplicate", "working"]))

    def test_split_gives_the_task_back(self):
        number, _ = combine.combine(self.store, 1, [2])
        number, _ = combine.combine(self.store, number, [3])
        self.assertEqual(self.store.draft(number)["draft"]["title"], "Fix the name (+2)")
        number, refused = combine.split(self.store, 2)
        row = self.store.draft(number)["draft"]
        self.assertEqual((refused, row["title"], row["size"]), ("", "Fix the name (+1)", "small"))
        self.assertNotIn("button", row["what"])
        self.assertEqual(row["done_when"], ["The name shows.", "No dot."], "the first task has this result too")
        self.assertEqual((len(row["questions"]), row["unclear"]), (1, []))
        number, _ = combine.split(self.store, 3)
        first = self.store.draft(number)["draft"]
        for key, value in self.store.draft(1)["draft"].items():
            self.assertEqual(first[key], value, key)
        self.assertEqual(self.states(), ["draft"] * 3)
        self.assertNotIn("same", self.store.draft(2)["draft"])
        ask = FakeClaude()
        ask.same = [match("T-0003", "T-0001")]
        self.assertEqual(repeats.compare_open(self.store, ask).joined, [], "the bot does not join them again")

    def test_a_part_can_have_parts(self):
        second, _ = combine.combine(self.store, 2, [3])
        number, _ = combine.combine(self.store, 1, [second])
        self.assertEqual({row["id"] for row in self.store.repeats(number)}, {"T-0002", "T-0003"})
        self.assertEqual(combine.split(self.store, 3), (0, "closed"), "its first task is not open")
        combine.split(self.store, second)
        self.assertEqual(self.store.draft(second)["draft"]["title"], "Fix the button (+1)")
        self.assertEqual([row["id"] for row in self.store.repeats(second)], ["T-0003"])

    def test_refused(self):
        self.store.start_work(3, "s", "small")
        self.store.add_batch([], "", [], [], [], [(draft(repo="Other"), []), (draft(missing=["Time"]), [])])
        for more, reason in (([3], "combine_closed"), ([1], "combine_closed"), ([4], "combine_closed"), ([], "combine_closed"),
                             ([2, 5], "combine_missing")):
            self.assertEqual(combine.combine(self.store, 1, more), (0, reason))
        self.assertEqual(combine.combine(self.store, 9, [1]), (0, "combine_closed"))
        self.assertEqual(self.states(), ["draft", "draft", "working", "draft", "draft"])

    def test_no_split_after_a_new_text_or_in_a_session(self):
        number, _ = combine.combine(self.store, 1, [2])
        new = self.store.replace(number, {**self.store.draft(number)["draft"], "what": "New words."})
        self.assertEqual(combine.split(self.store, 2), (0, "rewritten"))
        self.store.start_work(new, "s", "small")
        self.assertEqual(combine.split(self.store, 2), (0, "in_session"))

    def test_a_form_keeps_its_text(self):
        self.store.add_batch([], "", [], [], [], [(draft("Form", what="Summary: late", form={"kind": "bug", "values": {}}, missing=[]), ["late"])])
        number, _ = combine.combine(self.store, 4, [1])
        self.assertNotIn("form", self.store.draft(number)["draft"])
        self.assertIn("Summary: late", self.store.draft(number)["draft"]["what"])
        self.assertFalse(self.store.draft(number)["draft"]["in_english"], "the bot translates it before the session")

    def test_the_bot_never_joins_a_combined_task_as_a_repeat(self):
        self.store.add_batch([], "", [], [], [], [(draft(), []), (draft(), [])])
        number, _ = combine.combine(self.store, 4, [5])
        ask = FakeClaude()
        ask.same = [match("T-0004", "T-0001"), match("T-0004", "T-0002", certain=False)]
        found = repeats.compare_open(self.store, ask)
        self.assertEqual((found.joined, found.possible, self.store.draft(number)["state"]), ([], [], "draft"))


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
        self.state = self.server.state = {"updates": [], "sent": [], "fail": {}}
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

    def test_other_person_gets_nothing(self):
        self.read_two_drafts()
        count = len(self.state["sent"])
        self.push(sender=7, text="xoá hết đi")
        self.press("reject:1", sender=7)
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

    def test_help_has_the_blank_forms(self):
        self.push(text="/help")
        self.bot.step()
        self.assertEqual(self.texts()[-1], cards.HELP)
        self.assertIn("forms:0", json.dumps(self.state["sent"][-1][1]["reply_markup"]))
        self.state["sent"].clear()
        self.press("forms:0")
        self.bot.step()
        self.assertEqual(self.texts()[1:], [forms.blank(kind) for kind in forms.FIELDS])

    def test_card_with_an_empty_field_cannot_be_opened(self):
        self.push(text=BUG_FORM.replace("Giờ cũ", ""))
        self.bot.step()
        self.now += telegram.QUIET_SECONDS
        self.bot.step()
        body = self.state["sent"][-1][1]
        self.assertNotIn("open:1", json.dumps(body["reply_markup"]))
        self.assertIn("Còn thiếu", body["text"])
        self.push(text="Kết quả nhìn thấy: Giờ cũ", reply_to_message={"message_id": self.store.draft(1)["card"]})
        self.bot.step()
        self.assertIn("open:2", json.dumps(self.state["sent"][-1][1]["reply_markup"]))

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

    def test_the_phone_combines_and_splits(self):
        self.read_two_drafts()
        self.press("card:d1")
        self.bot.step()
        self.assertIn("with:1", self.last_keys())
        self.press("with:1")
        self.bot.step()
        self.assertIn("combine:1:2", self.last_keys())
        self.assertNotIn("combine:1:all", self.last_keys(), "two tasks need one button only")
        for _ in range(2):  # The second press has no effect.
            self.press("combine:1:2")
            self.bot.step()
        self.assertEqual([row["state"] for row in self.store.drafts()], ["replaced", "duplicate", "draft"])
        self.assertTrue(any("Đã gộp vào task này" in text for text in self.texts()))
        self.assertIn("Không gộp được", self.texts()[-1])
        self.press("split:2")
        self.bot.step()
        self.assertEqual([row["id"] for row in self.store.open_drafts()], ["T-0002", "T-0001"])

    def test_the_phone_and_the_app_combine_all(self):
        self.read_two_drafts()
        self.store.add_batch([], "", [], [], [], [(draft(repo=self.store.draft(1)["draft"].get("repo", "")), [])])
        self.bot.order(json.dumps({"id": "a", "do": "combine", "number": 1, "task": "T-0001", "note": "T-0002 T-0003"}))
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], "done")
        self.assertEqual([row["id"] for row in self.store.open_drafts()], ["T-0001"])
        self.bot.order(json.dumps({"id": "b", "do": "combine", "number": 1, "task": "T-0001", "note": "T-0002"}))
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], "combine_closed")

    def test_bot_joins_the_old_repeats(self):
        self.read_two_drafts()
        self.send(BUG_FORM)
        self.ask.same = [match("T-0003", "T-0001"), match("T-0002", "T-0001", certain=False)]
        self.store.set("compared", "[]")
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

    def test_a_doubt_is_shown_one_time(self):
        self.read_two_drafts()
        self.ask.same = [match("T-0002", "T-0001", certain=False)]
        counts = [len(self.texts())]
        for _ in range(2):
            self.store.set("compared", "[]")
            self.bot.step()
            counts.append(len(self.texts()))
        self.assertGreater(counts[1], counts[0])
        self.assertEqual(counts[2], counts[1])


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
        self.ask.results = [extraction()]
        self.send("chat")
        self.step("repo:1")
        self.assertIn("move:1:server", self.keys())
        self.step("move:1:server")
        new = self.store.draft(3)
        self.assertEqual((new["draft"]["repo"], new["id"], len(self.ask.calls)), ("server", "T-0001", 1))
        self.assertEqual(self.store.draft(1)["state"], "replaced")
        self.step("move:3:server")
        self.assertEqual(len(self.store.drafts()), 3)

    def test_app_gives_the_repository_with_the_request(self):
        self.store.add_item("from the phone", None)
        for repo, result in (("other", "no_repo"), ("server", "done")):
            self.bot.order(json.dumps({"id": "k", "do": "add", "note": BUG_FORM, "repo": repo}))
            self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], result)
        self.assertEqual([row["draft"]["repo"] for row in self.store.drafts()], ["server"])
        self.assertEqual([row["text"] for row in self.store.waiting()], ["from the phone"])

    def test_app_gives_the_files_of_a_form(self):
        path = self.store.folder / "packages" / "k.zip"
        path.parent.mkdir()
        path.write_bytes(package(BUG_FORM, ("ảnh.png", PNG)))
        for result, count in (("done", 1), ("error", 1)):  # The second time, the package is not there.
            self.bot.order(json.dumps({"id": "k", "do": "add", "note": BUG_FORM, "repo": "server", "package": True}))
            self.assertEqual(json.loads(self.store.get("replies"))[-1]["result"], result)
            self.assertEqual(len(self.store.drafts()), count)
        self.assertEqual(self.store.files_of(self.store.drafts()), [("ảnh.png", PNG)])
        self.assertFalse(path.exists())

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
        self.agents = agents.Agents(self.store, {"look": ["opus", "codex"]}, run=self.run, clock=lambda: self.now)

    def ask(self, step="look", **options):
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
        self.assertEqual((caught.exception.until, caught.exception.step), (3000.0, "look"))
        self.run.limits = {"sonnet": None, "codex": 3000.0}
        with self.assertRaises(agents.NoQuota) as caught:
            self.ask("intake")
        self.assertEqual(self.agents.free_at("haiku"), self.now + agents.UNKNOWN_SECONDS, "the limit is for all of Claude")

    def test_agent_that_fails_is_not_used(self):
        self.run.broken = {"opus"}
        self.assertEqual(self.ask()[1]["agent"], "codex")
        self.run.broken = {"codex", "opus"}
        with self.assertRaisesRegex(claude_cli.ClaudeError, "not installed"):
            self.ask()

    def test_finished_steps_do_not_run_again(self):
        def kept():
            return self.store.db.execute("SELECT count(*) FROM result").fetchone()[0]

        def work():
            with self.agents.work("open:1"):
                self.ask("intake")
                self.ask()
        self.run.limits = {"opus": 2000.0, "codex": 2000.0}
        with self.assertRaises(agents.NoQuota):
            work()
        self.now, self.run.limits = 2001.0, {}
        work()
        self.assertEqual(self.run.names, ["sonnet", "opus"])
        self.assertEqual(kept(), 0)
        with self.assertRaises(ValueError), self.agents.work("open:1"):
            self.ask()
            raise ValueError
        self.assertEqual(kept(), 0, "an old result can be the cause of the error")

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
            self.assertEqual(call[call.index("--sandbox") + 1], "read-only")
            self.assertEqual(Path(call[call.index("-i") + 1]).read_bytes(), PNG)
            self.assertEqual(json.loads(Path(call[call.index("--output-schema") + 1]).read_text()), {"type": "object"})
            self.assertIn("đồng hồ", options["input"].decode())
            Path(call[call.index("-o") + 1]).write_text('{"a": "ồ"}', encoding="utf-8")
            return mock.Mock(stdout=b'{"type": "turn.completed"}', stderr=b"")
        with mock.patch("shutil.which", return_value="codex"), mock.patch("subprocess.run", run):
            result, _ = codex_cli.ask("", "đồng hồ", [PNG], {"type": "object"}, folder=self.root)
        self.assertEqual(result, {"a": "ồ"})


class QuotaTests(BotBase):
    """The bot keeps the work without quota, and the owner starts it again."""

    def setUp(self):
        super().setUp()
        self.ask.results = []
        self.fake = FakeAgents(self.ask)
        self.configs = [pipeline.Config(self.make_repo(), "main", name="web")]
        self.bot = self.make_bot()
        self.bot._ask = agents.Agents(self.store, run=self.fake, clock=lambda: self.now)

    def do(self, data="", *results):
        self.ask.results = list(results)
        if data:
            self.press(data)
        self.bot.step()

    def test_translation_waits_for_quota_and_then_continues(self):
        self.push(text=BUG_FORM)
        self.do()
        self.now += telegram.QUIET_SECONDS
        self.fake.limits = {name: self.now + 3600 for name in ("codex", "sonnet", "opus", "haiku")}
        self.do()
        self.assertIn("The task is not in English yet", self.texts()[-1])
        with mock.patch.object(handoff, "_start", return_value="s1") as start, mock.patch.object(claude_cli, "find_claude", return_value="claude"):
            self.do("open:1")
            self.assertIn("tạm dừng ở bước viết tiếng Anh", self.texts()[-1])
            [held] = json.loads(self.store.get("held"))
            self.assertEqual((held["id"], held["task"], held["until"]), ("open:1", "T-0001", self.now + 3600))
            self.fake.limits = {}
            count = len(self.texts())
            self.do()
            self.assertEqual(len(self.texts()), count, "no message before the time")
            self.now += 3601
            self.do()
            self.do()
            self.assertEqual(sum("có thể đã có hạn mức lại" in text for text in self.texts()), 1)
            self.assertEqual(self.ask.wrote, [], "the bot does not start the work")
            self.do("go:open:1")
            start.assert_called_once()
        self.assertEqual((self.store.draft(1)["state"], self.store.get("held")), ("working", "[]"))
        self.do("go:open:1")
        self.assertIn("đã được xử lý", self.texts()[-1])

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
        self.do("go:read:0", extraction())
        self.assertEqual([row["draft"]["repo"] for row in self.store.drafts()], ["web", "web"])


class DiscoverTests(BotBase):
    """The bot offers the repositories of the sessions. The owner can hide one."""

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
        self.assertIn("hide:my-app", json.dumps(self.state["sent"][-1][1]["reply_markup"]))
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

    def test_app_hides_and_shows(self):
        self.session("app", *self.NODE)
        self.session("bare")
        self.look()

        def order(do, repo, note=""):
            self.bot.order(json.dumps({"id": "k", "do": do, "repo": repo, "note": note}))
            return json.loads(self.store.get("replies"))[-1]["result"]
        self.assertEqual(order("hide", "app"), "done")
        self.assertEqual(json.loads(self.store.get("repos")), ["stride", "bare"])
        self.assertIsNotNone(self.finder.get("app"), "its tasks can go on")
        self.assertEqual(order("hide", "stride"), "no_repo")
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

    def test_missing_or_old_database(self):
        self.assertEqual(discover.known_roots(self.root / "none.db"), [])
        (self.root / "bad.db").write_bytes(b"x" * 2000)
        self.assertEqual(discover.known_roots(self.root / "bad.db"), [])


class BotOpenTests(BotBase):
    """The owner opens a session of Claude Code with a button, and says when the task is done."""

    def setUp(self):
        super().setUp()
        self.ask.results = []
        self.configs = [pipeline.Config(self.make_repo(), "main", name="web")]
        self.bot = self.make_bot()
        self.started, self.stop = [], None
        for target, name, new in ((claude_cli, "find_claude", lambda: "claude"), (handoff, "_start", self.start)):
            patch = mock.patch.object(target, name, new)
            patch.start()
            self.addCleanup(patch.stop)

    def start(self, command, folder, session=""):
        if self.stop:
            raise self.stop
        self.started.append(command)
        return session or "s1"

    def tap(self, data, **extra):
        self.press(data, **extra)
        self.bot.step()

    def send_form(self):
        self.push(text=BUG_FORM)
        self.bot.step()
        self.now += telegram.QUIET_SECONDS
        self.bot.step()

    def keys(self):
        return json.dumps([body["reply_markup"] for _, body in self.state["sent"] if "reply_markup" in body][-1])

    def order(self, do, number=0, task="T-0001", **more):
        self.bot.order(json.dumps({"id": "k", "do": do, "number": number, "task": task, **more}))
        reply = json.loads(self.store.get("replies"))[-1]
        return reply["result"], reply["number"]

    def finished_check(self):
        self.send_form()
        self.tap("open:1")
        check = {"state": "failed", "manual": True, "session": "v1", "at": 1, "summary": "The date is wrong."}
        self.store.set_verify(1, check)
        state = {"verify": check, "session": {"state": "waits", "stage": "code"}}
        patch = mock.patch.object(telegram.sessions, "task_state", return_value=state)
        patch.start()
        self.addCleanup(patch.stop)
        return check

    def test_return_to_work_in_the_app(self):
        check = self.finished_check()
        with mock.patch.object(telegram.sessions, "to_session", side_effect=[False, True]) as send:
            self.assertEqual(self.order("revise", 1, ask="old", note="Use UTC")[0], "stale_check")
            send.assert_not_called()
            self.assertEqual(self.order("revise", 1, ask="v1", note="Use UTC")[0], "done")
            self.assertIn("Use UTC", send.call_args.args[2])
            self.assertIn(check["summary"], send.call_args.args[2])
            self.assertEqual(self.order("revise", 1, ask="v1", note="Use UTC")[0], "stale_check")
        draft = self.store.draft(1)["draft"]
        self.assertNotIn("verify", draft)
        self.assertEqual((draft["previous_check"], draft["change_request"]), (check, "Use UTC"))

    def test_return_to_work_uses_the_report_of_this_task_only(self):
        self.finished_check()
        waiting = [{"number": n, "session": {"ask": {"id": f"r{n}", "kind": "report"}}} for n in (2, 1)]
        with mock.patch.dict(telegram.sessions._link, {"key": "test"}), mock.patch.object(telegram.sessions, "waiting", return_value=waiting):
            self.assertEqual(self.order("revise", 1, ask="v1", note="Use UTC")[0], "done")
        sent, = json.loads(self.store.get("session_orders"))
        self.assertEqual(sent["id"], "r1")
        self.assertIn("Use UTC", json.loads(sent["order"])["text"])
        self.assertEqual(len(self.started), 1)

    def test_return_to_work_from_a_reply_on_the_phone(self):
        check = self.finished_check()
        self.tap("card:d1")
        self.assertIn("revise:1:v1", self.keys())
        self.tap("revise:1:v1")
        self.push(text="Use UTC", reply_to_message={"message_id": len(self.state["sent"])})
        with mock.patch.object(telegram.sessions, "to_session", return_value=True) as send:
            self.bot.step()
            send.assert_called_once()
        self.assertEqual(self.store.draft(1)["draft"]["previous_check"], check)
        self.assertEqual(self.store.waiting_count(), 0)

    def test_the_inbox_cannot_take_a_change_request(self):
        self.finished_check()
        self.tap("revise:1:v1")
        self.push(text="Use UTC", reply_to_message={"message_id": len(self.state["sent"])})
        self.bot.desk.take(self.bot._updates(int(self.store.get("offset", "0")), 0))
        self.assertEqual(self.bot.desk._count(), 0)
        self.bot.desk._ask_inbox("ask", 0)
        update, = self.store.news()
        self.assertEqual(update["revision"], "1:v1")

    def test_keep_the_result_if_the_author_cannot_take_the_changes(self):
        check = self.finished_check()
        with mock.patch.object(telegram.sessions, "to_session", return_value=False), mock.patch.object(handoff, "open_task", return_value=False):
            self.assertEqual(self.order("revise", 1, ask="v1", note="Use UTC")[0], "no_author")
        self.assertEqual(self.store.draft(1)["draft"]["verify"], check)

    def test_start_a_check_in_the_app_or_on_the_phone(self):
        self.send_form()
        self.tap("open:1")
        with mock.patch.object(telegram.sessions, "task_state", return_value={"can_check": False}):
            self.assertEqual(self.order("check", 1)[0], "check_unavailable")
        with mock.patch.object(telegram.sessions, "task_state", return_value={"can_check": True}):
            self.tap("card:d1")
            self.assertIn("check:1", self.keys())
            self.tap("check:1")
            self.assertEqual(self.store.draft(1)["draft"]["verify"]["state"], "runs")
            self.assertEqual(self.order("done", 1)[0], "checking")
            self.assertNotIn("done:1", self.keys())
            self.assertEqual(self.order("check", 1)[0], "check_unavailable")
            self.store.set_verify(1, {"state": "error", "manual": True, "summary": "No quota."})
            self.assertEqual(self.order("check", 1)[0], "done")
            self.assertEqual(self.store.draft(1)["state"], "working")

    def test_open_and_done(self):
        self.send_form()
        self.assertIn("open:1", self.keys())
        self.tap("open:1", sender=7)
        self.assertEqual(self.started, [])
        with self.store.db as db:  # A task of an older version is not in English.
            db.execute("UPDATE draft SET body=json_remove(body,'$.in_english')")
        seen = []
        self.ask.watch = lambda: seen.append(json.loads(self.store.get("work")))
        self.tap("open:1")
        self.assertEqual((len(self.started), [(work["id"], work["step"]) for work in seen]), (1, [("T-0001", "english")]))
        self.assertEqual((self.store.draft(1)["state"], self.store.get("work")), ("working", ""))
        self.assertIn("T-0001: đã mở phiên Claude Code trong web", self.texts()[-1])
        self.assertIn('"T-0001 The clock is late"', html.unescape(self.texts()[-1]))
        self.assertIn("done:1", self.keys())
        self.push(text="/tasks")
        self.bot.step()
        self.assertIn("Đang làm:\n• T-0001, đang mở trong Claude Code", self.texts()[-1])
        self.tap("done:1")
        self.assertEqual(self.store.draft(1)["state"], "done")
        self.assertIn("ĐÃ XONG", self.texts("editMessageText")[-1])
        self.tap("open:1")
        self.assertEqual((len(self.started), self.store.draft(1)["state"]), (2, "working"), "the session continues")

    def test_error_keeps_the_task(self):
        self.send_form()
        self.stop = claude_cli.ClaudeError("Workspace not trusted.")
        self.tap("open:1")
        self.assertIn("Workspace not trusted.", self.texts()[-1])
        self.assertEqual(self.store.draft(1)["state"], "draft")
        self.assertEqual(self.order("done", 1), ("closed", 0), "a task without a session cannot be done")

    def test_button_of_an_older_version(self):
        self.send_form()
        for data in ("plan:1", "build:1", "push:1", "approve:1", "q:p1:0"):
            self.tap(data)
        self.assertEqual((self.started, self.store.draft(1)["state"]), ([], "draft"))
        self.assertIn(cards.OLD_BUTTON, self.texts("answerCallbackQuery"))

    def test_app_gives_the_same_orders_without_telegram(self):
        self.bot.api = None
        self.assertEqual(self.order("add", note=BUG_FORM, repo="web"), ("done", 1))
        self.assertEqual(self.order("correct", 1, note="Chỉ sửa web"), ("done", 2))
        self.assertEqual(self.order("open", 1)[0], "closed")
        self.assertEqual(self.order("open", 2, "T-0007")[0], "closed")
        self.assertEqual(self.order("forever", 2)[0], "closed")
        self.assertEqual(self.started, [])
        self.assertEqual(self.order("open", 2)[0], "done")
        self.assertIn("Chỉ sửa web", self.started[0][-1])
        self.assertEqual(self.order("done", 2)[0], "done")

    def test_order_changes_the_card_on_the_phone(self):
        self.send_form()
        self.assertEqual(self.order("reject", 1)[0], "done")
        self.assertIn("ĐÃ BỎ", self.texts("editMessageText")[-1])
        self.assertEqual(self.order("open", 1)[0], "closed")

    def test_work_ends_when_the_connection_breaks(self):
        self.send_form()
        self.state["fail"] = {"sendMessage": 502, "editMessageText": 502}
        self.assertEqual(self.order("open", 1)[0], "done")
        self.assertEqual(self.store.draft(1)["state"], "working")
        self.state["fail"] = {}
        self.bot.step()
        self.assertIn("đã mở phiên Claude Code", "".join(self.texts()))

    def test_error_and_a_line_that_is_not_an_order(self):
        self.send_form()
        self.stop = claude_cli.ClaudeError("limit")
        self.assertEqual(self.order("open", 1)[0], "error")
        self.assertEqual(json.loads(self.store.get("replies"))[-1]["detail"], "limit")
        for line in ("x", "[]", '{"id": 1}', '{"id": 1, "do": "open", "number": "x"}'):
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
                                ({"repo": ".", "agents": {"look": ["gpt"]}}, "agents, look"),
                                ({"repo": ".", "agents": {"push": ["opus"]}}, "unknown step")]:
            code, error = self.service(settings)
            self.assertEqual(code, intake.NOT_READY)
            self.assertIn(words, error)

    def test_service_reads_the_options_and_shows_a_crash(self):
        example = json.loads((INTAKE / "bot.example.json").read_text(encoding="utf-8"))
        (self.store.folder / "telegram.json").write_text('{"token": "SECRET", "owner": 42}', encoding="utf-8")
        with mock.patch.object(telegram, "Bot") as bot, mock.patch.object(intake.threading, "Thread"):
            bot.return_value.forever.side_effect = ValueError("private text")
            with self.assertRaises(ValueError):
                one = {**example["repos"]["my-repository"], "repo": ".", "check": ["npm test"], "when": {}}  # Names of an older version.
                self.service({**example, "repos": {"web": one, "server": {"repo": "."}}, "form_url": "https://x"})
        config, other = bot.call_args.args[2]
        self.assertEqual((config.name, other.name, other.skip), ("web", "server", ()))
        self.assertEqual((config.ref, bot.call_args.kwargs["form_url"]), ("origin/main", "https://x"))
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
                # The test does not need a live agent to rewrite old questions.
                bot = _make(api, *args, talker_agents=lambda *_: NoTalk(), **options)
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
