"""Tests for the intake prototype. Run: python -m unittest discover -s proto/intake/tests

The chat text in these tests is invented. Never put a real chat in this repository.
"""
import contextlib
import io
import json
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

import cards  # noqa: E402
import claude_cli  # noqa: E402
import forms  # noqa: E402
import intake  # noqa: E402
import model  # noqa: E402
import pipeline  # noqa: E402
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


class FakeClaude:
    """It gives prepared results and records the calls."""

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def __call__(self, system, text, pictures, schema, *, model, folder=None):
        self.calls.append({"text": text, "pictures": pictures, "folder": folder})
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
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

    def test_form_uses_no_extract_step_and_the_code_step_cannot_change_it(self):
        self.store.add_item("", PNG)
        self.store.add_item(BUG_FORM, None)
        result = grounding(0)
        result["drafts"][0].update(title="Other", what="Other", done_when=["Other"], suspects=["Maybe src/clock.py."],
                                   questions=[{"text": "Múi giờ nào?", "blocking": False}])
        ask = FakeClaude(result)
        numbers, warnings = pipeline.run(self.store, pipeline.Config(self.make_repo(), "main"), ask)
        self.assertEqual((len(ask.calls), len(numbers), warnings), (1, 1, []))
        self.assertEqual(ask.calls[0]["pictures"], [PNG])
        row = self.store.draft(numbers[0])
        self.assertEqual((row["draft"]["title"], row["draft"]["done_when"]), ("Đồng hồ bị trễ", ["Giờ mới"]))
        self.assertIn("Lúc xảy ra: 2026-12-23 08:55", row["draft"]["what"])
        self.assertEqual([item["text"] for item in row["draft"]["questions"]], ["Múi giờ nào?"])
        text = pipeline.approve(self.store, numbers[0]).read_text(encoding="utf-8")
        self.assertIn("not proven, check before a repair)\n- Maybe src/clock.py.", text)

    def test_form_with_an_empty_field_waits_for_the_answer(self):
        self.store.add_item(BUG_FORM.replace("Giờ cũ", ""), PNG)
        config, ask = pipeline.Config(self.make_repo(), "main"), FakeClaude(grounding(0))
        numbers, _ = pipeline.run(self.store, config, ask)
        self.assertEqual(ask.calls, [])
        self.assertIsNone(pipeline.approve(self.store, numbers[0]))
        self.assertEqual(pipeline.questions(self.store, 1), ["Kết quả nhìn thấy:"])
        with self.assertRaisesRegex(forms.FormError, "Kết quả nhìn thấy"):
            pipeline.revise(self.store, config, numbers[0], "ok", ask)
        new = pipeline.revise(self.store, config, numbers[0], "Kết quả nhìn thấy: Giờ cũ", ask)
        self.assertEqual(ask.calls[0]["pictures"], [PNG])
        self.assertIn("Kết quả nhìn thấy: Giờ cũ", self.store.draft(new)["quotes"][0])
        self.assertTrue(pipeline.approve(self.store, new).is_file())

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
        self.assertLessEqual(len(text), cards.LIMIT)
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
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = self.path.rsplit("/", 1)[1]
        state = self.server.state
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


class BotTests(Base):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TelegramServer)
        self.state = self.server.state = {"updates": [], "sent": [], "fail": {}}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.now, self.log = 1000.0, []
        self.ask = FakeClaude(extraction())
        self.api = telegram.Api("SECRET", f"http://127.0.0.1:{self.server.server_port}")
        self.bot = self.make_bot()

    def make_bot(self):
        return telegram.Bot(self.api, self.store, pipeline.Config(), OWNER, clock=lambda: self.now, say=self.log.append,
                            run=lambda store, config: pipeline.run(store, config, self.ask),
                            revise=lambda *args: pipeline.revise(*args, self.ask))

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


if __name__ == "__main__":
    unittest.main()
