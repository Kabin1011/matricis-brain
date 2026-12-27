"""Test the pipeline runner without a model."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipe  # noqa: E402

BANK = {"shell": ["npx vitest *"], "turns": 5, "timeout": 5}


def value(args, name):
    return args[args.index(name) + 1]


class Commands(unittest.TestCase):
    def make(self, tool, write):
        with (tempfile.TemporaryDirectory() as folder, mock.patch.object(pipe, "claude", lambda: "claude"),
              mock.patch.object(pipe, "LC", Path(folder))):
            args, env = pipe.command(tool, "sonnet", write, BANK, Path(folder))
            settings = json.loads(Path(value(args, "--settings")).read_text()) if "--settings" in args else {}
            servers = json.loads(Path(value(args, "--mcp-config")).read_text())["mcpServers"]
        return args, env, settings, servers

    def test_a_reader_gets_no_tool_that_writes(self):
        for tool in ("none", "gov", "hyb"):
            args, *_ = self.make(tool, False)
            for word in ("Edit", "Write", "Bash", "ctx_patch", "ctx_shell"):
                self.assertNotIn(word, value(args, "--tools") + value(args, "--allowedTools"))

    def test_each_context_tool_has_its_parts(self):
        self.assertEqual(self.make("none", True)[2:], ({}, {}))
        _, env, settings, servers = self.make("gov", True)
        self.assertEqual((servers, "PostToolUse" in settings["hooks"], env["LEAN_CTX_TELEMETRY"]), ({}, True, "off"))
        args, _, _, servers = self.make("hyb", True)
        self.assertIn("USERPROFILE", servers["lean-ctx"]["env"])
        self.assertNotIn("Grep", value(args, "--tools"))


class Log(unittest.TestCase):
    def test_the_tokens_of_all_results_count_and_the_cost_is_the_last_one(self):
        lines = [{"type": "result", "total_cost_usd": cost, "usage": {"output_tokens": 5, "cache_read_input_tokens": 7}} for cost in (1.0, 1.5)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "log")
            path.write_text("\n".join(map(json.dumps, lines)))
            row = pipe.read_log(path)
        self.assertEqual((row["cost"], row["output"], row["read"], row["write"]), (1.5, 10, 14, 0))


class Flow(unittest.TestCase):
    def roles(self, verdict):
        def session(wt, prompt, *rest):
            return {"text": verdict if "You are the reviewer" in prompt else "text", "cost": 1.0}
        with mock.patch.object(pipe, "session", session), mock.patch.object(pipe.ab, "full_diff", lambda wt: "diff"):
            return [row["role"] for row in pipe.flow("pipe", Path("."), "task", "none", "sonnet", BANK, Path("."), "n")]

    def test_a_fault_of_the_review_starts_one_repair(self):
        self.assertEqual(self.roles("PASS"), ["plan", "build", "review"])
        self.assertEqual(self.roles("FAIL\na.ts:1 wrong"), ["plan", "build", "review", "fix"])


if __name__ == "__main__":
    unittest.main()
