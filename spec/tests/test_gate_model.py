import copy
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from reference import gate_model  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(HERE), "schemas", "examples", "gate_report.valid.json")


def report():
    with open(EXAMPLE, encoding="utf-8") as handle:
        return json.load(handle)


class GateModel(unittest.TestCase):
    def test_valid_example_is_consistent(self):
        self.assertEqual(gate_model.consistency_errors(report()), [])

    def test_gate_with_no_checks_does_not_pass(self):
        r = report()
        r["checks"] = []
        self.assertFalse(gate_model.gate_passed(r))
        self.assertIn("passed does not agree with the checks", gate_model.consistency_errors(r))

    def test_one_failed_check_fails_the_gate(self):
        r = report()
        extra = copy.deepcopy(r["checks"][0])
        extra["name"] = "lint_clean"
        extra["passed"] = False
        r["checks"].append(extra)
        self.assertFalse(gate_model.gate_passed(r))
        self.assertIn("passed does not agree with the checks", gate_model.consistency_errors(r))

    def test_failed_gate_with_failed_check_is_consistent(self):
        r = report()
        r["checks"][0]["passed"] = False
        r["passed"] = False
        self.assertEqual(gate_model.consistency_errors(r), [])

    def test_late_gate_needs_new_head(self):
        r = report()
        r["gate"] = "G5"
        r["head_sha"] = r["base_sha"]
        self.assertEqual(gate_model.consistency_errors(r), ["G5 needs a head commit that is not the base commit"])

    def test_duplicate_check_names(self):
        r = report()
        r["checks"].append(copy.deepcopy(r["checks"][0]))
        self.assertIn("check names are not unique", gate_model.consistency_errors(r))


if __name__ == "__main__":
    unittest.main()
