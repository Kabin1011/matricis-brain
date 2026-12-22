"""Tests for the A/B runner. No agent, no network, no target repo."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ab  # noqa: E402


def row(task, arm, rep, cost, hidden=True):
    return {"task": task, "arm": arm, "rep": rep, "cost_usd": cost, "tokens_total": 100, "tokens_uncached": 10,
            "num_turns": 5, "tool_calls": 4, "tool_calls_before_first_edit": 2, "duration_ms": 1000,
            "hidden_pass": hidden, "module_tests_pass": True, "missed_files": []}


class CompareTest(unittest.TestCase):
    def test_saving_uses_the_mean_of_the_repetitions(self):
        rows = [row("T01", "lean", 1, 1.0), row("T01", "lean", 2, 3.0),
                row("T01", "leancg", 1, 1.0), row("T01", "leancg", 2, 2.0)]
        result = ab.compare_rows(rows, "lean", "leancg", {})
        self.assertAlmostEqual(result["sets"]["all"]["saving"]["cost_usd"][0], 0.25)

    def test_task_with_a_missing_run_is_dropped(self):
        rows = [row("T01", "lean", 1, 1.0), row("T01", "leancg", 1, 0.5), row("T02", "lean", 1, 9.0)]
        result = ab.compare_rows(rows, "lean", "leancg", {})
        self.assertEqual(result["dropped"], ["T02"])
        self.assertAlmostEqual(result["sets"]["all"]["saving"]["cost_usd"][0], 0.5)

    def test_groups_are_reported_apart(self):
        rows = [row(t, a, 1, 1.0) for t in ("T01", "T11") for a in ("lean", "leancg")]
        sets = ab.compare_rows(rows, "lean", "leancg", {"T11": "callers"})["sets"]
        self.assertEqual({k: v["tasks"] for k, v in sets.items()}, {"all": 2, "small": 1, "callers": 1})


class StreamTest(unittest.TestCase):
    def parse(self, items):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "s.jsonl"
            path.write_text("\n".join(json.dumps(i) for i in items), encoding="utf-8")
            return ab.parse_stream(path)

    def test_codegraph_calls_and_result_size(self):
        tool = "mcp__codegraph__codegraph_explore"
        out = self.parse([
            {"type": "system", "subtype": "init", "tools": ["Read", tool]},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "a", "name": tool, "input": {"query": "x"}},
                {"type": "tool_use", "id": "b", "name": tool, "input": {}},
                {"type": "tool_use", "id": "c", "name": "Read", "input": {"file_path": "f"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "a", "content": "12345"},
                {"type": "tool_result", "tool_use_id": "c", "content": "not counted"}]}},
            {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.1, "usage": {}}])
        self.assertTrue(out["cg_listed"])
        self.assertEqual((out["cg_calls"], out["cg_empty_calls"], out["cg_result_chars"]), (2, 1, 7))

    def test_a_log_without_a_result_is_marked(self):
        self.assertFalse(self.parse([{"type": "system", "subtype": "init", "tools": []}])["has_result"])


class ResumeTest(unittest.TestCase):
    def test_done_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "r.jsonl"
            self.assertEqual(ab.done_runs(path), set())
            path.write_text(json.dumps(row("T01", "lean", 2, 1.0)) + "\n", encoding="utf-8")
            self.assertEqual(ab.done_runs(path), {("T01", "lean", 2)})


if __name__ == "__main__":
    unittest.main()
