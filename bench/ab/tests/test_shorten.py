import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import shorten

PASS = "\n".join(f" ok src/file{n}.test.ts (3 tests) 12ms" for n in range(200))
DIFF = "\n".join(["diff --git a/a.ts b/a.ts", "index 1..2 100644", "--- a/a.ts", "+++ b/a.ts", "@@ -1,90 +1,90 @@",
                  *[f" same line number {n} of the file" for n in range(90)], "-old", "+new", "--- a sql comment that was removed",
                  "diff --git a/package-lock.json b/package-lock.json", "--- a/package-lock.json", "+++ b/package-lock.json",
                  "@@ -1 +1 @@", "-lock", "+lock2"])


class Shorten(unittest.TestCase):
    def test_tests_keep_the_faults_and_the_end(self):
        lines = PASS.split("\n")
        lines[100] = "AssertionError: expected 3 to be 4"
        made = shorten.shorten("npx vitest run", "\n".join(lines) + "\nTests  599 passed (600)")
        self.assertIn("expected 3 to be 4", made)
        self.assertIn("599 passed (600)", made)
        self.assertIn("file98", made)
        self.assertIn("lines not shown]", made)
        self.assertLess(len(made), 2000)

    def test_a_diff_keeps_each_changed_line(self):
        made = shorten.shorten("cd x && git diff main", DIFF)
        for line in ("-old", "+new", "--- a sql comment that was removed", "@@ -1,90 +1,90 @@", "+++ b/a.ts"):
            self.assertIn(line, made.split("\n"))
        self.assertNotIn("same line", made)
        self.assertNotIn("+lock2", made)
        self.assertIn("package-lock.json", made)

    def test_other_and_small_outputs_do_not_change(self):
        self.assertIsNone(shorten.shorten("cat a.txt", PASS))
        self.assertIsNone(shorten.shorten("npm test", "ok"))
        self.assertIsNone(shorten.shorten("git diff --stat", "a | 2\n" * 900))

    def run_hook(self, text, folder):
        return subprocess.run([sys.executable, str(HERE / "shorten.py")], input=text.encode(), capture_output=True,
                              env=dict(os.environ, SHORTEN_DIR=str(folder)))

    def test_the_hook_keeps_the_full_output_and_the_form(self):
        with tempfile.TemporaryDirectory() as folder:
            event = {"tool_name": "Bash", "tool_input": {"command": "npm test"},
                     "tool_response": {"stdout": PASS, "stderr": "", "interrupted": False, "isImage": False}}
            done = self.run_hook(json.dumps(event), folder)
            made = json.loads(done.stdout)["hookSpecificOutput"]["updatedToolOutput"]
            self.assertEqual(set(made), set(event["tool_response"]))
            [path] = Path(folder).iterdir()
            self.assertIn(path.as_posix(), made["stdout"])
            self.assertEqual(path.read_text(encoding="utf-8"), PASS)

    def test_the_hook_fails_open(self):
        with tempfile.TemporaryDirectory() as folder:
            for text in ("not json", "[]", json.dumps({"tool_input": {"command": "npm test"}, "tool_response": "text"})):
                done = self.run_hook(text, folder)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))


if __name__ == "__main__":
    unittest.main()
