import collections
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import audit


def call(at, name, read, write, out, block):
    return {"type": "assistant", "timestamp": at, "message": {
        "id": name, "model": "claude-opus-5-6", "content": [block],
        "usage": {"input_tokens": 0, "cache_read_input_tokens": read, "cache_creation_input_tokens": write,
                  "cache_creation": {"ephemeral_1h_input_tokens": write}, "output_tokens": out}}}


def said(at, content):
    return {"type": "user", "timestamp": at, "cwd": "repo", "message": {"role": "user", "content": content}}


def result(name):
    return [{"type": "tool_result", "tool_use_id": name, "content": "x" * 4000}]


ROWS = [
    said("2026-12-29T00:00:00Z", "hello"),
    call("2026-12-29T00:00:05Z", "m1", 0, 60000, 100, {"type": "tool_use", "id": "k1", "name": "Read", "input": {}}),
    said("2026-12-29T00:00:06Z", result("k1")),
    call("2026-12-29T00:00:10Z", "m2", 60000, 1100, 100, {"type": "tool_use", "id": "k2", "name": "Read", "input": {}}),
    said("2026-12-29T02:00:00Z", result("k2")),
    call("2026-12-29T02:00:10Z", "m3", 0, 62200, 200, {"type": "tool_use", "id": "k3", "name": "Edit", "input": {}}),
]


class Audit(unittest.TestCase):
    def test_costs_lost_cache_and_copies(self):
        with tempfile.TemporaryDirectory() as folder:
            path, seen = Path(folder) / "one.jsonl", set()
            path.write_text("\n".join(map(json.dumps, ROWS)), encoding="utf-8")
            calls, kind = audit.read(path, seen)
            total = audit.empty()
            audit.study(calls, total)
            self.assertEqual(kind, "normal session")
            self.assertAlmostEqual(total["cost"], 123300 * 8 + 60000 * .2 + 400 * 20)
            self.assertAlmostEqual(sum(total["part"].values()) + total["output"], total["cost"])
            self.assertEqual(total["lost_count"], collections.Counter({"after 1 hour": 1}))
            self.assertAlmostEqual(total["lost"]["after 1 hour"], 61100 * 8)
            self.assertEqual(len(total["waits"]), 1)
            self.assertLess(audit.keep_warm(total, 3)[0], 0)  # Two small calls cost less than one second write.
            self.assertAlmostEqual(total["five"], 123300 * 5 + 60000 * .2 + 400 * 20)
            self.assertEqual(audit.read(path, seen)[0], [])  # A copy of the session adds nothing.


if __name__ == "__main__":
    unittest.main()
