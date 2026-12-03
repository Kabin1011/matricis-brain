"""Evaluate the FTS5 router against the week 0 path-only BM25 baseline.

Usage:
  python proto/router/evaluate.py --questions <csv> --db <path> <repo paths...>
         [--weights PATH:SUMMARY ...] [--scope all|repo] [--latency-runs N] [--llm-summaries <jsonl>]

With --llm-summaries, a second database is built with the behaviour column from the cache of
llm_summaries.py. The output then shows a third router, "FTS5 + LLM text". The behaviour weight is
index.BEHAVIOUR_WEIGHT. Without the flag, the output is as in M1.

Only rows with status APPROVED or DRAFT count. DRAFT rows are machine-made.
DIRECT draft questions contain the symbol name, so they are easy for lexical search.
The output has numbers and category names only. It never prints file content, paths or repo names.
"""
from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import index  # noqa: E402
import summarize  # noqa: E402  (sets sys.path for matricis_w0)
from matricis_w0 import routing  # noqa: E402
from matricis_w0.common import norm_path  # noqa: E402

COUNTED = {"APPROVED", "DRAFT"}
DEFAULT_WEIGHT_SETS = [(1.0, 1.0), (3.0, 1.0), (1.0, 3.0)]


def load_questions(path: str) -> tuple[list[dict], dict[str, int]]:
    """Return the rows that count, and the number of rows for each counted status."""
    with open(path, encoding="utf-8-sig", newline="") as handle:
        rows = [row for row in csv.DictReader(handle) if row.get("question")]
    counts = {status: sum(1 for r in rows if r.get("status", "APPROVED").upper() == status) for status in COUNTED}
    return [r for r in rows if r.get("status", "APPROVED").upper() in COUNTED], counts


def truth_keys(row: dict, repo_names: set[str]) -> set[str]:
    """Return the correct units of a question as 'repo/unit' keys (same rule as routing.evaluate)."""
    truth = set()
    for item in row["correct_subfolders"].split(";"):
        item = item.strip().strip("/")
        if item:
            truth.add(item if item.split("/")[0] in repo_names and item != row["repo"] else f"{row['repo']}/{item}")
    return truth


def baseline_docs(repos: list[str]) -> dict[str, list[str]]:
    docs: dict[str, list[str]] = {}
    for repo in repos:
        repo = norm_path(os.path.abspath(repo))
        name = PurePosixPath(repo).name
        files = routing.tracked_files(repo)
        units = routing.find_units(files)
        for f in files:
            docs.setdefault(f"{name}/{routing.unit_for_file(f, units)}", []).extend(routing.tokens(f))
    return docs


class Tally:
    def __init__(self) -> None:
        self.by_cat: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # hit@1, hit@k, count

    def add(self, category: str, hit1: bool, hitk: bool) -> None:
        cell = self.by_cat[category]
        cell[0] += int(hit1)
        cell[1] += int(hitk)
        cell[2] += 1

    def total(self) -> list[int]:
        return [sum(c[i] for c in self.by_cat.values()) for i in range(3)]

    def lines(self, k: int) -> list[str]:
        out = []
        for cat, (h1, hk, n) in sorted(self.by_cat.items()):
            out.append(f"  {cat}: recall@1={h1 / n:.2f} recall@{k}={hk / n:.2f} (n={n})")
        h1, hk, n = self.total()
        out.append(f"  ALL: recall@1={h1 / n:.2f} recall@{k}={hk / n:.2f} (n={n})")
        return out


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def run_fts(label, db, weight_sets, rows, args, repo_names, id_to_name, name_to_id, base, extra=""):
    """Run one FTS5 router over all questions for each weight set. Print numbers. Return the best result."""
    conn = sqlite3.connect(db)
    best = None
    for w_path, w_summary in weight_sets:
        tally = Tally()
        latencies: list[float] = []
        for row in rows:
            truth = truth_keys(row, repo_names)
            rid = name_to_id.get(row["repo"]) if args.scope == "repo" else None
            result = [f"{id_to_name[r['repo_id']]}/{r['rel_path']}"
                      for r in index.route(conn, row["question"], args.k, rid, w_path, w_summary)]
            tally.add(row.get("category", "?"), bool(result) and result[0] in truth, bool(truth & set(result)))
            for _ in range(args.latency_runs):
                started = time.perf_counter()
                index.route(conn, row["question"], args.k, rid, w_path, w_summary)
                latencies.append((time.perf_counter() - started) * 1000)
        h1, hk, n = tally.total()
        print(f"{label}, weights path={w_path:g} summary={w_summary:g}{extra}:")
        print("\n".join(tally.lines(args.k)))
        print(f"  route() latency: p50={percentile(latencies, 0.5):.2f} ms p95={percentile(latencies, 0.95):.2f} ms "
              f"(n={len(latencies)})")
        if best is None or (hk, h1) > best[0]:
            best = ((hk, h1), (w_path, w_summary))
    conn.close()
    bh1, bhk, bn = base.total()
    print(f"best weights ({label}): path={best[1][0]:g} summary={best[1][1]:g} "
          f"recall@{args.k}={best[0][0] / bn:.2f} (baseline {bhk / bn:.2f}, delta {(best[0][0] - bhk) / bn:+.2f})")
    return best, base


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--questions", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--weights", action="append", metavar="PATH:SUMMARY",
                        help="bm25 column weights, for example 3:1. Repeat for a sweep.")
    parser.add_argument("--scope", choices=["all", "repo"], default="all",
                        help="all: search all repos (like the baseline). repo: search only the repo of the question.")
    parser.add_argument("--latency-runs", type=int, default=20)
    parser.add_argument("--llm-summaries", metavar="JSONL", default=None,
                        help="cache of llm_summaries.py. Adds the router FTS5 + LLM text. Default: off.")
    parser.add_argument("repos", nargs="+")
    args = parser.parse_args(argv)

    weight_sets = [tuple(float(x) for x in w.split(":")) for w in args.weights] if args.weights else DEFAULT_WEIGHT_SETS
    stats = index.build_index(args.db, args.repos)
    rows, status_counts = load_questions(args.questions)
    if not rows:
        print("No APPROVED or DRAFT questions.")
        return 1
    repo_names = {PurePosixPath(norm_path(os.path.abspath(r))).name for r in args.repos}
    id_to_name = {index.repo_id_for(r): PurePosixPath(norm_path(os.path.abspath(r))).name for r in args.repos}
    name_to_id = {name: rid for rid, name in id_to_name.items()}

    print(f"questions counted: {len(rows)} (APPROVED={status_counts['APPROVED']} DRAFT={status_counts['DRAFT']})")
    print(f"scope={args.scope} k={args.k} repos={stats['repos']} units={stats['units']}")
    print(f"index build time: {stats['seconds']:.2f} s")

    # Baseline: path-only BM25 (week 0 logic).
    docs = baseline_docs(args.repos)
    routers = {None: routing.BM25(docs)}
    if args.scope == "repo":
        routers = {name: routing.BM25({k_: v for k_, v in docs.items() if k_.startswith(name + "/")})
                   for name in repo_names}
    base = Tally()
    for row in rows:
        truth = truth_keys(row, repo_names)
        router = routers.get(row["repo"] if args.scope == "repo" else None) or routers.get(None)
        if router is None:
            continue
        result = [key for key, _ in router.search(row["question"], args.k)]
        base.add(row.get("category", "?"), bool(result) and result[0] in truth, bool(truth & set(result)))
    print("Baseline (BM25 over file paths):")
    print("\n".join(base.lines(args.k)))

    # FTS5 router, one run for each weight set.
    run_fts("FTS5 router", args.db, weight_sets, rows, args, repo_names, id_to_name, name_to_id,
                               base)
    if args.llm_summaries:
        llm_db = str(Path(args.db).with_name(Path(args.db).stem + "-llm" + Path(args.db).suffix))
        llm_stats = index.build_index(llm_db, args.repos, args.llm_summaries)
        print(f"LLM index: units={llm_stats['units']} with_behaviour={llm_stats['with_behaviour']} "
              f"build time: {llm_stats['seconds']:.2f} s")
        run_fts("FTS5 + LLM text", llm_db, weight_sets, rows, args, repo_names, id_to_name, name_to_id, base,
                extra=f" behaviour={index.BEHAVIOUR_WEIGHT:g}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
