import glob
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMAS = os.path.join(os.path.dirname(HERE), "schemas")
EXAMPLES = os.path.join(SCHEMAS, "examples")
sys.path.insert(0, SCHEMAS)

import minivalidate  # noqa: E402

TYPES = ["handoff", "report", "overlap", "route_result", "pre_tool_decision", "errors",
         "ticket", "record", "council_message", "gate_report"]


def load(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class SchemaFiles(unittest.TestCase):
    def test_all_schemas_are_valid_json_and_supported(self):
        for name in TYPES:
            path = os.path.join(SCHEMAS, f"{name}.v0.schema.json")
            with self.subTest(schema=name):
                schema = load(path)
                self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
                self.assertTrue(schema["$id"].startswith("https://matricis.dev/schemas/v0/"))
                minivalidate.check_schema(schema)

    def test_no_other_schema_files(self):
        found = sorted(os.path.basename(p) for p in glob.glob(os.path.join(SCHEMAS, "*.schema.json")))
        self.assertEqual(found, sorted(f"{t}.v0.schema.json" for t in TYPES))


class Examples(unittest.TestCase):
    def setUp(self):
        self.registry = minivalidate.load_registry(SCHEMAS)

    def _examples(self, kind, pattern):
        out = sorted(glob.glob(os.path.join(EXAMPLES, f"{kind}.{pattern}")))
        self.assertTrue(out, f"no examples for {kind} {pattern}")
        return out

    def test_valid_examples_pass(self):
        for name in TYPES:
            schema = load(os.path.join(SCHEMAS, f"{name}.v0.schema.json"))
            for path in self._examples(name, "valid*.json"):
                with self.subTest(example=os.path.basename(path)):
                    self.assertEqual(minivalidate.errors(load(path), schema, self.registry), [])

    def test_invalid_examples_fail(self):
        for name in TYPES:
            schema = load(os.path.join(SCHEMAS, f"{name}.v0.schema.json"))
            paths = self._examples(name, "invalid-*.json")
            self.assertGreaterEqual(len(paths), 2, name)
            for path in paths:
                with self.subTest(example=os.path.basename(path)):
                    self.assertNotEqual(minivalidate.errors(load(path), schema, self.registry), [])

    def test_ref_without_sha_names_the_rule(self):
        schema = load(os.path.join(SCHEMAS, "handoff.v0.schema.json"))
        found = minivalidate.errors(load(os.path.join(EXAMPLES, "handoff.invalid-ref-no-sha.json")), schema, self.registry)
        self.assertTrue(any("oneOf" in e for e in found), found)

    def test_verified_without_evidence_names_the_rule(self):
        schema = load(os.path.join(SCHEMAS, "report.v0.schema.json"))
        found = minivalidate.errors(load(os.path.join(EXAMPLES, "report.invalid-verified-no-evidence.json")), schema, self.registry)
        self.assertTrue(any("evidence" in e for e in found), found)

    def test_deny_without_reason_names_the_rule(self):
        schema = load(os.path.join(SCHEMAS, "pre_tool_decision.v0.schema.json"))
        found = minivalidate.errors(load(os.path.join(EXAMPLES, "pre_tool_decision.invalid-deny-no-reason.json")), schema, self.registry)
        self.assertTrue(any("reason" in e for e in found), found)


class SecondBrainRules(unittest.TestCase):
    """Each invalid example of the second brain schemas fails for its own rule, not by chance."""

    CASES = {
        "ticket.invalid-repo-bucket-no-repo-id.json": "oneOf",
        "ticket.invalid-unsorted-no-kind.json": "oneOf",
        "ticket.invalid-confidence-above-one.json": "/confidence",
        "ticket.invalid-state.json": "/state",
        "record.invalid-verified-no-verifier.json": "verified_by",
        "record.invalid-verified-no-sha.json": "commit_sha",
        "record.invalid-summary-too-long.json": "/summary",
        "record.invalid-negative-cost.json": "/metrics/cost_usd",
        "council_message.invalid-critique-no-reply-to.json": "in_reply_to",
        "council_message.invalid-ref-no-sha.json": "/refs/0",
        "council_message.invalid-kind.json": "/kind",
        "gate_report.invalid-command-no-log.json": "log_sha256",
        "gate_report.invalid-gate.json": "/gate",
        "gate_report.invalid-head-sha.json": "/head_sha",
    }

    def test_each_invalid_example_names_its_rule(self):
        registry = minivalidate.load_registry(SCHEMAS)
        for name, rule in self.CASES.items():
            schema = load(os.path.join(SCHEMAS, name.split(".")[0] + ".v0.schema.json"))
            with self.subTest(example=name):
                found = minivalidate.errors(load(os.path.join(EXAMPLES, name)), schema, registry)
                self.assertEqual(len(found), 1, found)
                self.assertIn(rule, found[0])


class Validator(unittest.TestCase):
    def test_rejects_unknown_keyword(self):
        for keyword in ("minLength", "format", "allOf", "exclusiveMinimum", "patternProperties", "unevaluatedProperties"):
            with self.subTest(keyword=keyword):
                with self.assertRaises(minivalidate.SchemaError):
                    minivalidate.check_schema({"type": "string", keyword: 1})

    def test_rejects_unknown_keyword_in_nested_schema(self):
        nested = {"type": "object", "properties": {"a": {"type": "array", "items": {"minLength": 1}}}}
        with self.assertRaises(minivalidate.SchemaError):
            minivalidate.check_schema(nested)

    def test_rejects_additional_properties_true(self):
        with self.assertRaises(minivalidate.SchemaError):
            minivalidate.check_schema({"type": "object", "additionalProperties": True})

    def test_validate_raises_on_bad_schema_before_checking(self):
        with self.assertRaises(minivalidate.SchemaError):
            minivalidate.validate("x", {"minLength": 5})

    def test_basic_keywords(self):
        reg = {}
        self.assertEqual(minivalidate.errors(1, {"type": "integer"}, reg), [])
        self.assertNotEqual(minivalidate.errors(True, {"type": "integer"}, reg), [])
        self.assertNotEqual(minivalidate.errors(True, {"type": "number"}, reg), [])
        self.assertNotEqual(minivalidate.errors(True, {"const": 1}, reg), [])
        self.assertNotEqual(minivalidate.errors(0, {"enum": [False]}, reg), [])
        self.assertNotEqual(minivalidate.errors({"a": 1}, {"type": "object", "additionalProperties": False}, reg), [])
        self.assertNotEqual(minivalidate.errors("ab", {"maxLength": 1}, reg), [])
        self.assertNotEqual(minivalidate.errors([1, 2], {"maxItems": 1}, reg), [])
        self.assertNotEqual(minivalidate.errors("a", {"pattern": "^b$"}, reg), [])

    def test_minimum_and_maximum(self):
        reg = {}
        schema = {"type": "number", "minimum": 0, "maximum": 1}
        self.assertEqual(minivalidate.errors(0.5, schema, reg), [])
        self.assertNotEqual(minivalidate.errors(-0.1, schema, reg), [])
        self.assertNotEqual(minivalidate.errors(1.5, schema, reg), [])

    def test_ref_into_other_schema_file(self):
        reg = {"https://matricis.dev/schemas/v0/a.json": {"$defs": {"Id": {"type": "string", "pattern": "^a$"}}}}
        schema = {"$ref": "https://matricis.dev/schemas/v0/a.json#/$defs/Id"}
        self.assertEqual(minivalidate.errors("a", schema, reg), [])
        self.assertNotEqual(minivalidate.errors("b", schema, reg), [])

    def test_unknown_ref_raises(self):
        with self.assertRaises(minivalidate.SchemaError):
            minivalidate.errors({}, {"$ref": "https://matricis.dev/schemas/v0/none.json"}, {})


if __name__ == "__main__":
    unittest.main()
