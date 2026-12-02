"""Tests for the router prototype. Run: python -m unittest discover -s proto/router/tests"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROUTER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROUTER))

import index  # noqa: E402
import summarize  # noqa: E402


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    auth = repo / "services" / "auth"
    write(auth / "token.py", "def refresh_login_token():\n    pass\n")
    write(auth / "store.py", "class SessionStore:\n    pass\n")
    write(auth / "util.py", "import services.auth.token\n")
    billing = repo / "services" / "billing"
    write(billing / "README.md", "# Billing\n\nHandles chargeback disputes and refund approval for shops.\n\nMore text.\n")
    for name in ("ledger.py", "entries.py", "misc.py"):
        write(billing / name, f"import services.auth.token\n\ndef {name[:-3]}_helper():\n    pass\n")
    inventory = repo / "services" / "inventory"
    write(inventory / "alloc.py", "class WarehouseShelfAllocator:\n    pass\n")
    write(inventory / "one.py", "x = 1\n")
    write(inventory / "two.py", "y = 2\n")
    write(inventory / "test_alloc.py", "def test_one():\n    pass\n")
    write(repo / "web" / "pages" / "a.ts", "import { x } from './b'\nexport function renderInvoice() {}\n")
    write(repo / "web" / "pages" / "b.ts", "export const x = 1\n")
    write(repo / "web" / "pages" / "c.ts", "import '../lib/money'\n")
    write(repo / "web" / "lib" / "package.json",
          json.dumps({"name": "money-lib", "description": "Currency rounding helpers"}))
    write(repo / "web" / "lib" / "money.ts", "export function roundInvoicePrice() {}\n")
    write(repo / "web" / "lib" / "fmt.ts", "export const formatter = 1\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    return repo


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = make_repo(self.root)
        self.db = str(self.root / "router.db")
        self.stats = index.build_index(self.db, [str(self.repo)])

    def tearDown(self):
        self.tmp.cleanup()

    def paths(self, query, **kwargs):
        return [r["rel_path"] for r in index.route(self.db, query, **kwargs)]

    def test_units_found(self):
        conn = sqlite3.connect(self.db)
        found = {row[0] for row in conn.execute("SELECT rel_path FROM unit")}
        conn.close()
        self.assertTrue({"services/auth", "services/billing", "services/inventory", "web/pages", "web/lib"} <= found)
        self.assertEqual(self.stats["units"], len(found))

    def test_result_fields(self):
        result = index.route(self.db, "session store")[0]
        self.assertEqual(set(result), {"unit_id", "repo_id", "rel_path", "score", "summary", "commit_sha", "stale"})
        self.assertEqual(result["commit_sha"], summarize.head_sha(str(self.repo)))
        self.assertGreater(result["score"], 0)
        self.assertLessEqual(len(result["summary"]), summarize.MAX_SUMMARY_CHARS)

    def test_summary_is_deterministic(self):
        first = summarize.summarize_repo(str(self.repo))
        second = summarize.summarize_repo(str(self.repo))
        self.assertEqual(first, second)
        other_db = str(self.root / "other.db")
        index.build_index(other_db, [str(self.repo)])
        query = "SELECT rel_path, summary, source_hash FROM unit ORDER BY rel_path"
        rows = []
        for path in (self.db, other_db):
            conn = sqlite3.connect(path)
            rows.append(conn.execute(query).fetchall())
            conn.close()
        self.assertEqual(rows[0], rows[1])

    def test_summary_sections(self):
        summaries = {u["rel_path"]: u["summary"] for u in summarize.summarize_repo(str(self.repo))["units"]}
        self.assertIn("refresh login token", summaries["services/auth"])
        self.assertIn("imported by services/billing", summaries["services/auth"])
        self.assertIn("chargeback disputes", summaries["services/billing"])
        self.assertIn("money-lib", summaries["web/lib"])
        self.assertIn("currency rounding helpers", summaries["web/lib"].lower())
        self.assertIn("alloc", summaries["services/inventory"].split("tests")[-1])

    def test_stale_detection(self):
        before = {u["rel_path"]: u["source_hash"] for u in summarize.summarize_repo(str(self.repo))["units"]}
        self.assertEqual(index.mark_stale(self.db, str(self.repo))["stale"], 0)
        write(self.repo / "services" / "auth" / "store.py", "class SessionStore:\n    x = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "change")
        after = {u["rel_path"]: u["source_hash"] for u in summarize.summarize_repo(str(self.repo))["units"]}
        self.assertNotEqual(before["services/auth"], after["services/auth"])
        self.assertEqual(before["services/billing"], after["services/billing"])
        counts = index.mark_stale(self.db, str(self.repo))
        self.assertGreaterEqual(counts["stale"], 1)
        flags = {r["rel_path"]: r["stale"] for r in index.route(self.db, "session store")}
        self.assertTrue(flags["services/auth"])
        self.assertEqual(summarize.source_hashes(str(self.repo))["services/auth"], after["services/auth"])

    def test_route_indirect_question_readme(self):
        # The words are in the README only. They are not in any path.
        self.assertEqual(self.paths("who approves a refund after a chargeback dispute")[0], "services/billing")

    def test_route_indirect_question_symbol(self):
        # The words are in a class name only.
        self.assertEqual(self.paths("how does shelf allocator pick a slot")[0], "services/inventory")

    def test_route_manifest_description(self):
        self.assertEqual(self.paths("currency rounding")[0], "web/lib")

    def test_repo_filter(self):
        other = make_repo(self.root / "second")
        index.build_index(self.db, [str(self.repo), str(other)])
        rid = index.repo_id_for(str(other))
        results = index.route(self.db, "session store", k=5, repo_id=rid)
        self.assertTrue(results)
        self.assertTrue(all(r["repo_id"] == rid for r in results))

    def test_query_expression(self):
        self.assertEqual(index.match_expression("Where is the refreshLoginToken?"),
                         '"refresh"* OR "login"* OR "token"*')
        self.assertEqual(index.match_expression("the of a"), "")
        self.assertEqual(index.route(self.db, "the of a"), [])

    def test_latency(self):
        conn = sqlite3.connect(self.db)
        worst = 0.0
        for query in ("refresh login token", "refund chargeback dispute", "currency rounding", "session store"):
            started = time.perf_counter()
            index.route(conn, query)
            worst = max(worst, (time.perf_counter() - started) * 1000)
        conn.close()
        self.assertLess(worst, 200)
        started = time.perf_counter()
        index.route(self.db, "refresh login token")  # includes opening the database
        self.assertLess((time.perf_counter() - started) * 1000, 200)


if __name__ == "__main__":
    unittest.main()
