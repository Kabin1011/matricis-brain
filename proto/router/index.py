"""FTS5 router prototype for MVP-1 (decision D-001).

The router returns subfolder paths with a score, a summary and a commit SHA.
It never reads code for the agent. Standard library only.

The tables follow crates/matricis-core/migrations/0001_init.sql: repo, unit, unit_fts, edge.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import summarize  # noqa: E402
from matricis_w0.common import norm_path  # noqa: E402
from matricis_w0.routing import tokens  # noqa: E402

SCHEMA = """
CREATE TABLE schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL);
CREATE TABLE repo (
  repo_id    TEXT PRIMARY KEY,
  root_path  TEXT NOT NULL UNIQUE,
  partition  TEXT NOT NULL DEFAULT 'default',
  created_at TEXT NOT NULL
);
CREATE TABLE unit (
  unit_id     TEXT PRIMARY KEY,
  repo_id     TEXT NOT NULL REFERENCES repo(repo_id),
  rel_path    TEXT NOT NULL,
  summary     TEXT NOT NULL,
  source_hash TEXT NOT NULL,
  commit_sha  TEXT NOT NULL,
  stale       INTEGER NOT NULL DEFAULT 0,
  updated_at  TEXT NOT NULL
);
CREATE VIRTUAL TABLE unit_fts USING fts5(unit_id UNINDEXED, rel_path, summary);
CREATE TABLE edge (
  src_unit TEXT NOT NULL REFERENCES unit(unit_id),
  dst_unit TEXT NOT NULL REFERENCES unit(unit_id),
  kind     TEXT NOT NULL CHECK (kind IN ('IMPORTS','TESTS')),
  PRIMARY KEY (src_unit, dst_unit, kind)
);
"""

# Common English words. They carry no routing signal.
STOP_WORDS = frozenset("""
a about after all also am an and any are as at be been being but by can could did do does doing for from
had has have how i if in into is it its just may me might more most must my no not of on or other our
out should so some than that the their them then there these they this those to up us use used using
was we were what when where which who why will with would you your
""".split())
# Words of the question template. They are in many queries and in no unit.
QUESTION_WORDS = frozenset("implemented implement affected parts change changes".split())

DEFAULT_WEIGHTS = (1.0, 1.0)  # (rel_path, summary)
# Weight of the LLM behaviour column. It was fixed before the blind results were known.
# It equals the weight of the summary column in the selected 3:1 setting.
BEHAVIOUR_WEIGHT = 1.0


def repo_id_for(path: str) -> str:
    """repo_id: first 16 hex digits of sha256 of the normalized absolute path."""
    normal = norm_path(os.path.abspath(path))
    return hashlib.sha256(normal.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def build_index(db_path: str, repos: list[str], llm_summaries: str | None = None) -> dict:
    """Build a new database. An old file at db_path is replaced. Returns counts and the time used.

    With llm_summaries (path of the JSONL cache of llm_summaries.py), the full-text table has a fourth
    column, behaviour. A unit without a cached text gets an empty column. Without it, the schema and
    the scores stay as in M1.
    """
    started = time.perf_counter()
    behaviour: dict = {}
    if llm_summaries:
        import llm_summaries as llm  # local import: the default path needs no LLM code
        behaviour = llm.load_cache(llm_summaries)
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(str(path) + suffix)
        except FileNotFoundError:
            pass
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHEMA)
        if llm_summaries:
            conn.execute("DROP TABLE unit_fts")
            conn.execute("CREATE VIRTUAL TABLE unit_fts USING fts5(unit_id UNINDEXED, rel_path, summary, behaviour)")
        conn.execute("INSERT INTO schema_version VALUES (1, ?)", (_now(),))
        unit_count = with_behaviour = 0
        for repo in repos:
            repo = os.path.abspath(repo)
            repo_id = repo_id_for(repo)
            result = summarize.summarize_repo(repo)
            now = _now()
            conn.execute("INSERT INTO repo (repo_id, root_path, created_at) VALUES (?, ?, ?)",
                         (repo_id, norm_path(repo), now))
            for unit in result["units"]:
                unit_id = f"{repo_id}:{unit['rel_path']}"
                conn.execute("INSERT INTO unit VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                             (unit_id, repo_id, unit["rel_path"], unit["summary"], unit["source_hash"],
                              result["commit_sha"], now))
                if llm_summaries:
                    text = behaviour.get((repo_id, unit["rel_path"], unit["source_hash"]), "")
                    with_behaviour += bool(text)
                    conn.execute("INSERT INTO unit_fts (unit_id, rel_path, summary, behaviour) VALUES (?, ?, ?, ?)",
                                 (unit_id, unit["rel_path"], unit["summary"], text))
                else:
                    conn.execute("INSERT INTO unit_fts (unit_id, rel_path, summary) VALUES (?, ?, ?)",
                                 (unit_id, unit["rel_path"], unit["summary"]))
                unit_count += 1
            for src, dst in result["edges"]:
                conn.execute("INSERT OR IGNORE INTO edge VALUES (?, ?, 'IMPORTS')",
                             (f"{repo_id}:{src}", f"{repo_id}:{dst}"))
        conn.commit()
    finally:
        conn.close()
    return {"repos": len(repos), "units": unit_count, "with_behaviour": with_behaviour,
            "seconds": time.perf_counter() - started}


def mark_stale(db: str | sqlite3.Connection, repo: str) -> dict:
    """Compare the stored source hashes with the tracked files now. Set unit.stale. Returns counts."""
    conn, owned = _connect(db)
    try:
        repo_id = repo_id_for(repo)
        current = summarize.source_hashes(os.path.abspath(repo))
        stale = fresh = 0
        for unit_id, rel_path, stored in conn.execute(
                "SELECT unit_id, rel_path, source_hash FROM unit WHERE repo_id = ?", (repo_id,)).fetchall():
            is_stale = int(current.get(rel_path) != stored)
            conn.execute("UPDATE unit SET stale = ? WHERE unit_id = ?", (is_stale, unit_id))
            stale += is_stale
            fresh += 1 - is_stale
        conn.commit()
        return {"stale": stale, "fresh": fresh}
    finally:
        if owned:
            conn.close()


def _connect(db: str | sqlite3.Connection) -> tuple[sqlite3.Connection, bool]:
    if isinstance(db, sqlite3.Connection):
        return db, False
    return sqlite3.connect(str(db)), True


def match_expression(query: str) -> str:
    """Turn a question into an FTS5 MATCH expression.

    Steps: tokens(); drop stop words; remove duplicates; prefix match for terms of 4+ letters; OR.
    """
    terms: dict[str, None] = {}
    for term in tokens(query):
        if term not in STOP_WORDS and term not in QUESTION_WORDS:
            terms.setdefault(term)
    return " OR ".join(f'"{term}"*' if len(term) >= 4 else f'"{term}"' for term in terms)


_SQL = """
SELECT u.unit_id, u.repo_id, u.rel_path, -bm25(unit_fts, 0.0, ?, ?{extra_weight}) AS score, u.summary,
       u.commit_sha, u.stale{extra_column}
FROM unit_fts JOIN unit u ON u.unit_id = unit_fts.unit_id
WHERE unit_fts MATCH ?{repo_filter}
ORDER BY score DESC, u.unit_id
LIMIT ?
"""


def has_behaviour(conn: sqlite3.Connection) -> bool:
    """True when the full-text table has the behaviour column (built with llm_summaries)."""
    return any(row[1] == "behaviour" for row in conn.execute("PRAGMA table_info(unit_fts)"))


def route(db: str | sqlite3.Connection, query: str, k: int = 5, repo_id: str | None = None,
          w_path: float = DEFAULT_WEIGHTS[0], w_summary: float = DEFAULT_WEIGHTS[1],
          w_behaviour: float = BEHAVIOUR_WEIGHT) -> list[dict]:
    """Return the k best units for the query: unit_id, rel_path, score, summary, commit_sha, stale.

    A higher score is better. w_path and w_summary are the FTS5 bm25 column weights.
    A database built with llm_summaries has a behaviour column. Then w_behaviour is its weight,
    and each result also has the key "behaviour".
    """
    expression = match_expression(query)
    if not expression:
        return []
    conn, owned = _connect(db)
    try:
        extra = has_behaviour(conn)
        args: list = [w_path, w_summary] + ([w_behaviour] if extra else []) + [expression]
        repo_filter = ""
        if repo_id:
            repo_filter = " AND u.repo_id = ?"
            args.append(repo_id)
        args.append(k)
        sql = _SQL.format(repo_filter=repo_filter, extra_weight=", ?" if extra else "",
                          extra_column=", unit_fts.behaviour" if extra else "")
        rows = conn.execute(sql, args).fetchall()
    finally:
        if owned:
            conn.close()
    results = [{"unit_id": r[0], "repo_id": r[1], "rel_path": r[2], "score": r[3], "summary": r[4],
                "commit_sha": r[5], "stale": bool(r[6])} for r in rows]
    if extra:
        for result, row in zip(results, rows):
            result["behaviour"] = row[7]
    return results
