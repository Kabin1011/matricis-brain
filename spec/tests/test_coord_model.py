import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reference.coord_model import Coordinator, normalize_path


ROOT = Path(__file__).resolve().parents[1]


def reduced_overlaps(value):
    return [
        {key: item[key] for key in ("level", "kind", "other_session")}
        for item in value
    ]


class CoordinatorScenarioTests(unittest.TestCase):
    def test_all_scenarios(self):
        files = sorted((ROOT / "scenarios").glob("S*.json"))
        self.assertEqual(len(files), 20)
        for file in files:
            with self.subTest(scenario=file.name):
                scenario = json.loads(file.read_text(encoding="utf-8"))
                model = Coordinator()
                for item in scenario["events"]:
                    result = model.apply(item["event"])
                    expected = item["expect"]
                    for key, value in expected.items():
                        actual = result.get(key)
                        if key == "overlaps":
                            actual = reduced_overlaps(actual or [])
                        self.assertEqual(actual, value, file.name)

    def test_normalization(self):
        self.assertEqual(normalize_path(r".\Src\x\..\App.py"), "src/app.py")
        self.assertEqual(normalize_path("SRC//APP.PY"), "src/app.py")

    def test_idle_at_exactly_fifteen_minutes(self):
        model = Coordinator()
        model.apply({"op": "register", "at": "2026-12-03T00:00:00Z", "session": "a",
                     "tool": "claude_code", "repo_id": "r", "worktree": "w"})
        result = model.apply({"op": "tick", "at": "2026-12-03T00:15:00Z"})
        self.assertEqual(result["idle"], ["a"])
        self.assertEqual(result["expired"], [])

    def test_expired_at_exactly_sixty_minutes(self):
        model = Coordinator()
        model.apply({"op": "register", "at": "2026-12-03T00:00:00Z", "session": "a",
                     "tool": "claude_code", "repo_id": "r", "worktree": "w"})
        model.apply({"op": "claim", "at": "2026-12-03T00:01:00Z", "session": "a",
                     "paths": ["x.py"]})
        result = model.apply({"op": "tick", "at": "2026-12-03T01:01:00Z"})
        self.assertEqual(result["expired"], ["a"])
        self.assertEqual(model.claims, {})

    def test_independent_scenarios_have_no_warning_or_block(self):
        for file in sorted((ROOT / "scenarios").glob("S*.json")):
            scenario = json.loads(file.read_text(encoding="utf-8"))
            if scenario["category"] != "INDEPENDENT":
                continue
            model = Coordinator()
            for item in scenario["events"]:
                result = model.apply(item["event"])
                for overlap in result.get("overlaps", []):
                    self.assertNotIn(overlap["level"], {"BLOCK", "WARN"}, file.name)


if __name__ == "__main__":
    unittest.main()


class ReviewFixTests(unittest.TestCase):
    """Rules added in the orchestrator review of M1-2."""

    def setUp(self):
        self.model = Coordinator()
        for session, repo in (("a", "r"), ("b", "r"), ("c", "r2")):
            self.model.apply({"op": "register", "at": "2026-12-03T10:00:00Z", "session": session,
                              "tool": "claude_code", "repo_id": repo, "worktree": "w"})

    def write(self, session, path, minute=1):
        return self.model.apply({"op": "pre_tool", "at": f"2026-12-03T10:{minute:02d}:00Z", "session": session,
                                 "tool_name": "Edit", "paths": [path]})

    def test_auto_claim_without_intent_gives_neighbour(self):
        self.write("a", "src/auth/a.py")
        result = self.write("b", "src/auth/b.py", 2)
        self.assertEqual([(o["level"], o["kind"]) for o in result["overlaps"]], [("WARN", "NEIGHBOUR")])

    def test_same_path_in_other_repo_does_not_replace_claim(self):
        self.write("a", "src/x.py")
        self.write("c", "src/x.py", 2)
        self.assertEqual(self.write("b", "src/x.py", 3)["permission"], "deny")

    def test_root_files_are_not_neighbours(self):
        self.write("a", "README.md")
        self.assertEqual(self.write("b", "package.json", 2)["overlaps"], [])

    def test_shell_write_alerts(self):
        self.write("a", "src/x.py")
        own = self.model.apply({"op": "fs_write", "at": "2026-12-03T10:02:00Z", "repo_id": "r",
                                "path": "src/x.py", "session": "a"})
        self.assertEqual(own["alerts"], [])
        other = self.model.apply({"op": "fs_write", "at": "2026-12-03T10:03:00Z", "repo_id": "r",
                                  "path": "SRC/x.py", "session": "b"})
        self.assertEqual(other["alerts"], [{"sessions": ["a", "b"], "path": "src/x.py"}])
