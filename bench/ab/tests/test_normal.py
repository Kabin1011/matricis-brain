import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import normal
import audit


def session(count, step=5000, start=60000, waits=(), out=500):
    """Make the calls of a session that grows by `step` tokens in each call."""
    calls, at, before = [], 0.0, 0
    for number in range(count):
        at += 7200 if number in waits else 20
        prompt = start + number * step
        read = 0 if number == 0 or number in waits else before
        calls.append({"at": at + 5, "asked": at, "end": at + 6, "model": "claude-opus-5-6", "read": read, "long": prompt - read, "short": 0,
                      "input": 0, "out": out, "results": {}, "big": 0, "cut": {}, "text": 0, "tool": 0, "used": []})
        before = prompt
        at += 6
    return calls


class Normal(unittest.TestCase):
    def test_without_a_change_the_replay_gives_the_recorded_cost(self):
        for calls in (session(1), session(80), session(50, waits=(10, 30))):
            self.assertAlmostEqual(normal.replay(calls), sum(map(normal.cost_of, calls)))
        calls = session(40) + [{**call, "at": call["at"] + 5000, "asked": call["asked"] + 5000, "end": call["end"] + 5000} for call in session(20)]
        self.assertAlmostEqual(normal.replay(calls), sum(map(normal.cost_of, calls)))

    def test_a_summary_at_a_limit_has_the_cost_of_a_hand_calculation(self):
        calls = session(4, step=50000, start=60000, out=0)  # Prompts: 60k, 110k, 160k, 210k.
        # Call 1: write 60k. Call 2: read 60k, write 50k. Then a summary: read 110k, 8k output, write 8k.
        # Call 3: read 68k, write 50k (118k). Then a summary again: read 118k, 8k output, write 8k. Call 4: read 68k, write 50k.
        hand = (60 * 8 + 60 * .2 + 50 * 8 + 110 * .2 + 8 * 20 + 8 * 8 + 68 * .2 + 50 * 8 + 118 * .2 + 8 * 20 + 8 * 8 + 68 * .2 + 50 * 8) * 1000
        self.assertAlmostEqual(normal.replay(calls, cap=100000), hand)

    def test_a_summary_before_a_wait_makes_the_second_write_small(self):
        calls = session(3, step=100000, start=60000, waits=(2,), out=0)  # Prompts: 60k, 160k, wait, 260k.
        # The summary reads 160k and gives 8k output. After the wait the call writes 68k and the new 100k.
        hand = (60 * 8 + 60 * .2 + 100 * 8 + 160 * .2 + 8 * 20 + 168 * 8) * 1000
        self.assertAlmostEqual(normal.replay(calls, idle=100000), hand)

    def test_a_known_prompt_after_a_summary_sets_the_size(self):
        calls = session(3, step=50000, start=60000, out=0)  # Prompts: 60k, 110k, 160k.
        # The summary reads 110k. The next prompt is 40k: 32k from the cache, 8k written, and the new 50k.
        hand = (60 * 8 + 60 * .2 + 50 * 8 + 110 * .2 + 8 * 20 + 8 * 8 + 40 * .2 + 50 * 8) * 1000
        self.assertAlmostEqual(normal.replay(calls, cap=100000, small=40000), hand)

    def test_a_real_summary_gives_its_prompt_and_the_growth_after_it(self):
        calls = session(60, step=1000, start=100000)
        for number in range(30, 60):  # The summary makes the prompt small. Then the agent reads 1,000 tokens more in each call.
            calls[number].update(read=0, long=50000 + (number - 30) * 2000)
        mark = {"type": "system", "subtype": "compact_boundary", "timestamp": "1970-01-01T00:00:00Z", "compactMetadata": {"trigger": "auto"}}
        import datetime
        mark["timestamp"] = datetime.datetime.fromtimestamp(calls[30]["asked"], datetime.timezone.utc).isoformat()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "s.jsonl"
            path.write_text(json.dumps(mark), encoding="utf-8")
            found, = normal.summaries(path, calls)
        self.assertEqual((found["trigger"], found["before"], found["after"], found["extra"]), ("auto", 129000, 50000, 20000))

    def test_the_facts_and_the_report(self):
        rows = [{"type": "user", "timestamp": "2026-12-29T00:00:00Z", "cwd": "C:/x/Stride", "entrypoint": "cli", "message": {"content": "Do it"}},
                {"type": "user", "timestamp": "2026-12-29T00:00:00Z", "message": {"content": "<system>no person</system>"}}]
        for number in range(2):
            rows += [{"type": "assistant", "timestamp": f"2026-12-29T00:00:0{number + 1}Z", "message": {"id": f"m{number}", "model": "claude-opus-5-6",
                      "content": [{"type": "tool_use", "id": f"k{number}", "name": "Read", "input": {"file_path": "a"}}],
                      "usage": {"cache_creation_input_tokens": 1000, "cache_read_input_tokens": number * 1000, "output_tokens": 5}}},
                     {"type": "user", "timestamp": f"2026-12-29T00:00:0{number + 1}Z", "message": {"content": [
                         {"type": "tool_result", "tool_use_id": f"k{number}", "content": "x" * 400}]}}]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "s.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            found = normal.facts(path)
            self.assertEqual((found["origin"], found["group"], found["people"], found["read"], found["again"]), ("cli", "stride", 1, 800, 400))
            calls, _ = audit.read(path, set())
            made = normal.report([{**found, "calls": calls, "cost": sum(map(normal.cost_of, calls)), "whole": True,
                                   "summaries": normal.summaries(path, calls), "beginning": normal.beginning(path)}])
        self.assertEqual(made["replay_check"], 0)
        self.assertEqual(made["read_again_percent_of_read_characters"], 50)
        self.assertNotIn("C:/x", json.dumps(made))


if __name__ == "__main__":
    unittest.main()
