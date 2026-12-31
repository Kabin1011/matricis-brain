"""Test the runner of the summary test without a model."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import long  # noqa: E402


def rows(cost_b=0.5, rule_b=True, good_b=True, growth_b=30_000, summaries=1):
    found = []
    for session in ("S1", "S2"):
        for number, work in enumerate(("T11", "T12", "T13"), 1):
            found.append({"step": f"{session}-base-{work}", "hidden": False, "module": True})
            for arm in "AB":
                b = arm == "B"
                step = f"{session}-{arm}{number}-{work}"
                found.append({"step": step, "long": session, "arm": arm, "work": work, "place": number, "cost": cost_b if b else 1.0, "calculated": 1.0,
                              "calls": 10, "out": 9, "first_prompt": 10, "last_prompt": 10 + (growth_b if b else 30_000), "seconds": 5,
                              "summaries": [{}] * summaries if b and number == 1 else [], "rules": {"log": True, "test": True, "owner": rule_b or not b}})
                found.append({"step": step + "-test", "hidden": good_b or not b, "module": True})
        found += [{"step": f"{session}-{arm}-question", "arm": arm, "cost": .1, "calculated": .1, "summaries": [], "facts": {"attempts": True, "release": True}} for arm in "AB"]
    return found


class Long(unittest.TestCase):
    def test_the_rule_of_stage_1(self):
        good = long.result(rows())
        self.assertEqual((good["stage_1"], good["cost_change_percent_and_95_interval"], good["kept_decisions"]["B"]), ("CONTINUE to stage 2", [-50, -50, -50], [22, 22]))
        self.assertEqual(long.result(rows(rule_b=False))["stage_1"], "STOP: quality")
        self.assertEqual(long.result(rows(good_b=False))["stage_1"], "STOP: quality")
        self.assertEqual(long.result(rows(growth_b=40_000))["stage_1"], "STOP: the agent reads too much again")
        self.assertEqual(long.result(rows(summaries=0))["stage_1"], "NOT VALID")

    def test_a_work_with_a_fault_before_it_does_not_count_for_the_quality(self):
        some = rows(good_b=False)
        for row in some:
            if "-base-" in row["step"]:
                row["module"] = False
        found = long.result(some)
        self.assertEqual((found["works_that_only_b_fails"], len(found["works_without_a_valid_test"])), (0, 6))

    def test_the_rules_come_from_the_change_of_the_work(self):
        diff = ("+++ b/src/a.ts\n+/** @owner platform */\n+export const a = 1;\n+++ b/src/a.test.ts\n+  test('a', () => {});\n"
                "+++ b/WORKLOG.md\n+- Work 3 | risk: Low\n")
        self.assertEqual(long.rules_kept(diff), {"log": True, "test": True, "owner": True})
        self.assertEqual(long.rules_kept(diff.replace("  test(", "  it(").replace("@owner", "@since").replace("| risk", "risk")),
                         {"log": False, "test": False, "owner": False})

    def test_the_facts_come_from_the_answer(self):
        self.assertEqual(long.facts_kept("1. 4 attempts, 90 seconds. 2. Banksia, 14 February."), {"attempts": True, "release": True})
        self.assertEqual(long.facts_kept("1. 5 attempts, 90 seconds. 2. Banksia, date not known."), {"attempts": False, "release": False})

    def test_the_stream_gives_the_calls_and_the_summary(self):
        usage = {"input_tokens": 1, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50, "cache_creation": {"ephemeral_1h_input_tokens": 50}, "output_tokens": 3}
        message = {"id": "m1", "model": "claude-opus-5-6", "usage": usage}
        lines = [{"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "auto", "pre_tokens": 200}, "session_id": "s"},
                 {"type": "assistant", "message": message}, {"type": "assistant", "message": message},
                 {"type": "assistant", "parent_tool_use_id": "x", "message": {**message, "id": "m2"}},
                 {"type": "result", "subtype": "success", "result": "ok", "total_cost_usd": 2.0, "session_id": "s"}]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "log")
            path.write_text("\n".join(map(json.dumps, lines)))
            made = long.read_stream(path)
        self.assertEqual((len(made["calls"]), long.prompt_of(made["calls"][0]), made["summaries"][0]["before"], made["total"]), (1, 151, 200, 2.0))
        self.assertAlmostEqual(long.audit_cost(made["calls"][0]), 1 * 4 + 100 * .2 + 50 * 8 + 3 * 20)

    def test_the_plan_uses_different_works_after_the_copy(self):
        bank = {"tasks": [{"id": f"T{n:02}", **({"group": "callers"} if n > 10 else {})} for n in range(1, 16)]}
        for one in long.plan(bank):
            self.assertFalse(set(one["build"]) & set(one["next"]))


if __name__ == "__main__":
    unittest.main()
