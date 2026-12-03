"""Tests for the LLM behaviour descriptions. The LLM call is always mocked. No network.

Run: python -m unittest discover -s proto/router/tests
"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(TESTS.parent))

import evaluate  # noqa: E402
import index  # noqa: E402
import llm_summaries as llm  # noqa: E402
import summarize  # noqa: E402
from test_router import git, make_repo, write  # noqa: E402


class FakeLlm:
    """A stand-in for call_claude. It counts the calls and returns a fixed text."""

    def __init__(self, text="Lets a shop owner settle a payment dispute and return money to a buyer."):
        self.text = text
        self.prompts = []

    def __call__(self, prompt, timeout=0):
        self.prompts.append(prompt)
        return self.text


class CacheKeyTests(unittest.TestCase):
    def test_key_has_three_parts(self):
        self.assertEqual(llm.cache_key("r", "a/b", "h"), ("r", "a/b", "h"))

    def test_load_cache_last_record_wins_and_skips_bad_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.jsonl"
            base = {"repo_id": "r", "unit": "u", "source_hash": "h", "prompt_version": llm.PROMPT_VERSION}
            lines = [json.dumps({**base, "text": "old"}), "not json",
                     json.dumps({**base, "text": "new"}),
                     json.dumps({**base, "unit": "v", "text": "x", "prompt_version": llm.PROMPT_VERSION + 1}),
                     json.dumps({"repo_id": "r"})]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            cache = llm.load_cache(path)
            self.assertEqual(cache, {("r", "u", "h"): "new"})

    def test_missing_cache_file_is_empty(self):
        self.assertEqual(llm.load_cache(Path("does-not-exist.jsonl")), {})


class InputBuilderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_input_is_capped(self):
        unit = self.root / "big"
        names = []
        for number in range(8):
            name = f"big/file{number}.py"
            names.append(name)
            write(self.root / name, "\n".join(f"value_{number}_{i} = {i}  # " + "x" * 150 for i in range(200)))
        text = llm.build_input(str(self.root), "big", "summary " * 50, names)
        self.assertLessEqual(len(text), llm.MAX_INPUT_CHARS)
        self.assertGreater(len(text), 3000)
        self.assertIn("Unit path: big", text)
        self.assertEqual(text.count("--- excerpt of"), llm.MAX_FILES)
        self.assertIn("Files (8):", text)

    def test_excerpt_has_at_most_60_lines(self):
        write(self.root / "u" / "a.py", "\n".join(f"x{i} = 1" for i in range(500)))
        body = llm.excerpt(str(self.root), "u/a.py", 100000)
        self.assertEqual(len(body.splitlines()), llm.EXCERPT_LINES)

    def test_file_selection_rules(self):
        files = {"u/main.py": "a = 1\n" * 3, "u/huge.py": "b = 1\n" * 500, "u/mid.py": "c = 1\n" * 50,
                 "u/small.py": "d = 1\n", "u/more.py": "e = 1\n" * 20, "u/test_main.py": "t = 1\n" * 900,
                 "u/secret_keys.py": "s = 1\n" * 900, "u/readme.md": "doc " * 900, "u/empty.py": ""}
        for name, content in files.items():
            write(self.root / name, content)
        chosen = llm.select_files(str(self.root), sorted(files))
        self.assertEqual(chosen[0], "u/main.py")
        self.assertEqual(chosen, ["u/main.py", "u/huge.py", "u/mid.py", "u/more.py"])

    def test_no_source_file_gives_header_only(self):
        write(self.root / "u" / "notes.md", "text")
        text = llm.build_input(str(self.root), "u", "summary", ["u/notes.md"])
        self.assertNotIn("excerpt", text)

    def test_answer_is_cleaned_and_capped(self):
        self.assertEqual(llm.clean_answer("**Does** this.\n\n`Also` that."), "Does this. Also that.")
        self.assertLessEqual(len(llm.clean_answer("word " * 1000)), llm.MAX_OUTPUT_CHARS)


class DescribeTests(unittest.TestCase):
    def test_retry_then_success(self):
        answers = iter([llm.LlmError("temporary"), "Good text."])

        def call(prompt, timeout):
            value = next(answers)
            if isinstance(value, Exception):
                raise value
            return value

        text, calls = llm.describe("p", call, retries=2, delay=0)
        self.assertEqual((text, calls), ("Good text.", 2))

    def test_all_attempts_fail(self):
        def call(prompt, timeout):
            raise llm.LlmError("exit 1: not logged in")

        with self.assertRaises(llm.LlmError) as caught:
            llm.describe("p", call, retries=1, delay=0)
        self.assertIn("not logged in", str(caught.exception))
        self.assertEqual(caught.exception.calls, 2)

    def test_call_claude_command_line(self):
        done = subprocess.CompletedProcess([], 0, stdout=b" text \n", stderr=b"")
        with mock.patch.object(llm.shutil, "which", return_value="claude"), \
                mock.patch.object(llm.subprocess, "run", return_value=done) as run:
            self.assertEqual(llm.call_claude("prompt", 5), "text")
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["claude", "-p", "--model", llm.MODEL])
        self.assertEqual(command[-1], "--")
        self.assertEqual(run.call_args.kwargs["input"], b"prompt")
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_call_claude_error_has_exact_text(self):
        failed = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"Please run /login")
        with mock.patch.object(llm.shutil, "which", return_value="claude"), \
                mock.patch.object(llm.subprocess, "run", return_value=failed):
            with self.assertRaises(llm.LlmError) as caught:
                llm.call_claude("prompt", 5)
        self.assertIn("Please run /login", str(caught.exception))


class EnsureAndFlagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = make_repo(self.root)
        self.cache = str(self.root / "llm.jsonl")
        self.db = str(self.root / "router.db")

    def tearDown(self):
        self.tmp.cleanup()

    def run_ensure(self, fake, **kwargs):
        return llm.ensure_summaries([str(self.repo)], self.cache, call=fake, delay=0, **kwargs)

    def test_second_run_makes_no_call(self):
        first = FakeLlm()
        stats = self.run_ensure(first)
        units = len(summarize.summarize_repo(str(self.repo))["units"])
        self.assertEqual((stats["calls"], stats["generated"], stats["cached"]), (units, units, 0))
        self.assertGreater(stats["input_chars"], 0)
        second = FakeLlm()
        stats = self.run_ensure(second)
        self.assertEqual((stats["calls"], stats["cached"]), (0, units))
        self.assertEqual(second.prompts, [])

    def test_only_changed_unit_is_called_again(self):
        self.run_ensure(FakeLlm())
        write(self.repo / "services" / "auth" / "store.py", "class SessionStore:\n    x = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "change")
        fake = FakeLlm()
        stats = self.run_ensure(fake)
        self.assertEqual(stats["calls"], 1)
        self.assertIn("Unit path: services/auth", fake.prompts[0])

    def test_dry_run_makes_no_call_and_no_file(self):
        fake = FakeLlm()
        stats = self.run_ensure(fake, dry_run=True)
        self.assertEqual(fake.prompts, [])
        self.assertGreater(stats["pending"], 0)
        self.assertFalse(Path(self.cache).exists())

    def test_failure_stops_and_keeps_finished_units(self):
        def broken(prompt, timeout=0):
            raise llm.LlmError("exit 1: quota")

        with self.assertRaises(llm.LlmError) as caught:
            self.run_ensure(broken, workers=1, retries=0)
        self.assertIn("quota", str(caught.exception))
        self.assertGreaterEqual(caught.exception.stats["failed"], 1)

    def test_default_index_has_no_behaviour_column(self):
        index.build_index(self.db, [str(self.repo)])
        conn = sqlite3.connect(self.db)
        try:
            self.assertFalse(index.has_behaviour(conn))
        finally:
            conn.close()
        self.assertNotIn("behaviour", index.route(self.db, "session store")[0])

    def test_flag_adds_behaviour_column_and_finds_behaviour_words(self):
        self.run_ensure(FakeLlm("Lets a shop owner settle a payment dispute."))
        stats = index.build_index(self.db, [str(self.repo)], self.cache)
        self.assertEqual(stats["with_behaviour"], stats["units"])
        conn = sqlite3.connect(self.db)
        try:
            self.assertTrue(index.has_behaviour(conn))
        finally:
            conn.close()
        result = index.route(self.db, "settle a payment dispute")
        self.assertTrue(result)
        self.assertIn("behaviour", result[0])
        self.assertIn("settle a payment dispute", result[0]["behaviour"])

    def test_flag_with_empty_cache_keeps_old_ranking(self):
        plain = str(self.root / "plain.db")
        flagged = str(self.root / "flagged.db")
        index.build_index(plain, [str(self.repo)])
        stats = index.build_index(flagged, [str(self.repo)], str(self.root / "missing.jsonl"))
        self.assertEqual(stats["with_behaviour"], 0)
        for query in ("session store", "refund chargeback dispute", "currency rounding"):
            old = [(r["rel_path"], round(r["score"], 9)) for r in index.route(plain, query, w_path=3, w_summary=1)]
            new = [(r["rel_path"], round(r["score"], 9)) for r in index.route(flagged, query, w_path=3, w_summary=1)]
            self.assertEqual(old, new)

    def test_unit_with_changed_source_gets_no_old_text(self):
        self.run_ensure(FakeLlm())
        write(self.repo / "services" / "auth" / "store.py", "class SessionStore:\n    x = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "change")
        stats = index.build_index(self.db, [str(self.repo)], self.cache)
        self.assertEqual(stats["with_behaviour"], stats["units"] - 1)

    def test_evaluate_flag_path(self):
        self.run_ensure(FakeLlm("Lets a shop owner settle a payment dispute."))
        questions = self.root / "q.csv"
        questions.write_text(
            "id,repo,question,correct_subfolders,category,status,hint\n"
            'q1,repo,"how does a shop owner settle a payment dispute",services/billing,INDIRECT,APPROVED,\n',
            encoding="utf-8")
        out = self.root / "out.txt"
        argv = ["--questions", str(questions), "--db", self.db, "--weights", "3:1", "--latency-runs", "1",
                "--llm-summaries", self.cache, str(self.repo)]
        with out.open("w", encoding="utf-8") as handle, mock.patch.object(sys, "stdout", handle):
            self.assertEqual(evaluate.main(argv), 0)
        text = out.read_text(encoding="utf-8")
        self.assertIn("FTS5 router, weights path=3 summary=1:", text)
        self.assertIn("FTS5 + LLM text, weights path=3 summary=1 behaviour=1:", text)
        self.assertIn("with_behaviour=", text)
        self.assertTrue(Path(self.db).with_name("router-llm.db").exists())

    def test_evaluate_default_has_no_llm_router(self):
        questions = self.root / "q.csv"
        questions.write_text(
            "id,repo,question,correct_subfolders,category,status,hint\n"
            'q1,repo,"session store",services/auth,DIRECT,APPROVED,\n', encoding="utf-8")
        out = self.root / "out.txt"
        with out.open("w", encoding="utf-8") as handle, mock.patch.object(sys, "stdout", handle):
            self.assertEqual(evaluate.main(["--questions", str(questions), "--db", self.db, "--weights", "3:1",
                                            "--latency-runs", "1", str(self.repo)]), 0)
        self.assertNotIn("LLM", out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
