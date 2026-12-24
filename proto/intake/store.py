"""SQLite store for the inbox and the drafts. Standard library only.

The data is private. It stays in %USERPROFILE%\\.matricis\\intake, never in a repository.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS item(
  id INTEGER PRIMARY KEY, update_id INTEGER UNIQUE, text TEXT NOT NULL, picture BLOB,
  received REAL NOT NULL, batch INTEGER);
CREATE TABLE IF NOT EXISTS batch(
  id INTEGER PRIMARY KEY, created REAL NOT NULL, commit_id TEXT, messages TEXT NOT NULL,
  warnings TEXT NOT NULL, stats TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS draft(
  id INTEGER PRIMARY KEY, batch INTEGER NOT NULL REFERENCES batch(id), state TEXT NOT NULL,
  body TEXT NOT NULL, quotes TEXT NOT NULL, card INTEGER, replaces INTEGER, changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS plan(
  id INTEGER PRIMARY KEY, draft INTEGER NOT NULL REFERENCES draft(id), state TEXT NOT NULL,
  body TEXT NOT NULL, card INTEGER, changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS result(
  scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, made REAL NOT NULL, PRIMARY KEY(scope, key));
CREATE TABLE IF NOT EXISTS setting(name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

KEEP_RESULTS_SECONDS = 14 * 86400


class Store:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.db = sqlite3.connect(folder / "intake.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)

    def close(self) -> None:
        self.db.close()

    # Results of finished steps. They stay only while the work waits for quota or stopped with the program.
    def result(self, scope: str, key: str):
        row = self.db.execute("SELECT value FROM result WHERE scope=? AND key=?", (scope, key)).fetchone()
        return json.loads(row["value"]) if row else None

    def has_results(self, scope: str) -> bool:
        return self.db.execute("SELECT 1 FROM result WHERE scope=? LIMIT 1", (scope,)).fetchone() is not None

    def keep_result(self, scope: str, key: str, value) -> None:
        with self.db:
            self.db.execute("DELETE FROM result WHERE made<?", (time.time() - KEEP_RESULTS_SECONDS,))
            self.db.execute("INSERT OR REPLACE INTO result VALUES(?,?,?,?)", (scope, key, json.dumps(value), time.time()))

    def forget_results(self, scope: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM result WHERE scope=?", (scope,))

    # Settings
    def get(self, name: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM setting WHERE name=?", (name,)).fetchone()
        return row["value"] if row else default

    def set(self, name: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO setting VALUES(?,?)", (name, value))

    # Inbox
    def add_item(self, text: str, picture: bytes | None, update_id: int | None = None) -> bool:
        """Keep one message. Return False when the same update is in the store already."""
        with self.db:
            done = self.db.execute(
                "INSERT OR IGNORE INTO item(update_id,text,picture,received) VALUES(?,?,?,?)",
                (update_id, text, picture, time.time()))
        return done.rowcount == 1

    def newest_item(self) -> int:
        return self.db.execute("SELECT coalesce(max(id),0) FROM item").fetchone()[0]

    def waiting(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM item WHERE batch IS NULL ORDER BY id").fetchall()

    def pictures(self, items: list[int]) -> tuple[bytes, ...]:
        rows = (self.db.execute("SELECT picture FROM item WHERE id=?", (item,)).fetchone() for item in items)
        return tuple(row["picture"] for row in rows if row and row["picture"])

    # Batches and drafts
    def add_batch(self, items: list[int], commit: str, messages: list, warnings: list, stats: list,
                  drafts: list[tuple[dict, list[str]]]) -> list[int]:
        """Keep the result and take the items out of the inbox, in one transaction."""
        now = time.time()
        with self.db:
            batch = self.db.execute(
                "INSERT INTO batch(created,commit_id,messages,warnings,stats) VALUES(?,?,?,?,?)",
                (now, commit, json.dumps(messages), json.dumps(warnings), json.dumps(stats))).lastrowid
            self.db.executemany("UPDATE item SET batch=? WHERE id=?", [(batch, item) for item in items])
            return [self.db.execute(
                "INSERT INTO draft(batch,state,body,quotes,changed) VALUES(?,'draft',?,?,?)",
                (batch, json.dumps(body), json.dumps(quotes), now)).lastrowid for body, quotes in drafts]

    def draft(self, number: int) -> dict | None:
        row = self.db.execute(
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch WHERE draft.id=?",
            (number,)).fetchone()
        return self._draft(row) if row else None

    def open_drafts(self) -> list[dict]:
        """Return the drafts that wait, and the approved ones whose plan is not finished."""
        rows = self.db.execute(
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch "
            "WHERE draft.state='draft' OR (draft.state='approved' AND EXISTS("
            "SELECT 1 FROM plan WHERE plan.draft=draft.id AND plan.state IN ('waiting','running','built'))) "
            "ORDER BY draft.id")
        return [self._draft(row) for row in rows]

    def name_repo(self, name: str) -> None:
        """Give a repository to the drafts of an older version, which knew one repository only."""
        with self.db:
            self.db.execute("UPDATE draft SET body=json_set(body,'$.repo',?) WHERE coalesce(json_extract(body,'$.repo'),'')=''",
                            (name,))

    # Repeated requests. "same" in the body names the first task. With the state "duplicate" the draft is
    # joined to it. With the state "draft" it is only a possible repeat.
    def repeats(self, number: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch "
            "WHERE draft.state='duplicate' AND json_extract(draft.body,'$.same.number')=? ORDER BY draft.id", (number,))
        return [self._draft(row) for row in rows]

    def not_compared(self) -> bool:
        """True if the bot did not compare an open task with the others yet."""
        done = json.loads(self.get("compared", "[]"))
        return any(row["number"] not in done for row in self.open_drafts())

    def set_compared(self, numbers: list[int]) -> None:
        done = json.loads(self.get("compared", "[]"))
        still = {row["number"] for row in self.open_drafts()}
        self.set("compared", json.dumps(sorted(still & {*done, *numbers})))

    def set_same(self, number: int, same: dict) -> None:
        with self.db:
            self.db.execute("UPDATE draft SET body=json_set(body,'$.same',json(?)) WHERE id=?",
                            (json.dumps(same), number))

    def join(self, number: int) -> bool:
        """Join a draft to the task in its field "same". Return False when one of them is closed."""
        row = self.draft(number)
        first = row and row["draft"].get("same", {}).get("number")
        if first not in [item["number"] for item in self.open_drafts()]:
            return False
        with self.db:
            done = self.db.execute("UPDATE draft SET state='duplicate', changed=? WHERE id=? AND state='draft'",
                                   (time.time(), number))
            if done.rowcount == 1:
                self._move_repeats(number, first)
                self.db.execute("UPDATE draft SET body=json_remove(body,'$.same') "
                                "WHERE id=? AND json_extract(body,'$.same.number')=?", (first, number))
        return done.rowcount == 1

    def split(self, number: int) -> int | None:
        """Open a joined draft again. Return the number of the task that it was joined to."""
        row = self.draft(number)
        if row is None or row["state"] != "duplicate":
            return None
        body = row["draft"]
        first = body.pop("same")["number"]
        body["not_same"] = body.get("not_same", []) + [first]
        with self.db:
            self.db.execute("UPDATE draft SET state='draft', body=?, changed=? WHERE id=?",
                            (json.dumps(body), time.time(), number))
        return first

    def _move_repeats(self, old: int, new: int) -> None:
        self.db.execute("UPDATE draft SET body=json_set(body,'$.same.number',?) "
                        "WHERE state IN ('draft','duplicate') AND json_extract(body,'$.same.number')=? AND id<>?",
                        (new, old, new))

    def drafts(self, state: str | None = None) -> list[dict]:
        rows = self.db.execute(
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch "
            "WHERE ? IS NULL OR draft.state=? ORDER BY draft.id", (state, state))
        return [self._draft(row) for row in rows]

    @staticmethod
    def _draft(row: sqlite3.Row) -> dict:
        return {"number": row["id"], "id": f"T-{row['id']:04d}", "batch": row["batch"], "state": row["state"],
                "draft": json.loads(row["body"]), "quotes": json.loads(row["quotes"]), "card": row["card"],
                # A draft that the owner moved to a different repository has a commit of its own.
                "commit": json.loads(row["body"]).get("commit") or row["commit_id"]}

    def batch(self, number: int) -> dict:
        row = self.db.execute("SELECT * FROM batch WHERE id=?", (number,)).fetchone()
        return {"messages": json.loads(row["messages"]), "warnings": json.loads(row["warnings"]),
                "stats": json.loads(row["stats"]), "commit": row["commit_id"]}

    def set_card(self, number: int, card: int) -> None:
        with self.db:
            self.db.execute("UPDATE draft SET card=? WHERE id=?", (card, number))

    def by_card(self, card: int) -> dict | None:
        row = self.db.execute("SELECT id FROM draft WHERE card=?", (card,)).fetchone()
        return self.draft(row["id"]) if row else None

    def decide(self, number: int, state: str) -> bool:
        """Move a draft to its final state. Return False when it already has one."""
        with self.db:
            done = self.db.execute("UPDATE draft SET state=?, changed=? WHERE id=? AND state='draft'",
                                   (state, time.time(), number))
        return done.rowcount == 1

    def replace(self, number: int, body: dict, quotes: list[str] | None = None) -> int | None:
        """Close a draft and add its new version. Return None when the draft is closed already."""
        with self.db:
            done = self.db.execute(
                "UPDATE draft SET state='replaced', changed=? WHERE id=? AND state='draft'", (time.time(), number))
            if done.rowcount != 1:
                return None
            new = self.db.execute(
                "INSERT INTO draft(batch,state,body,quotes,replaces,changed) "
                "SELECT batch,'draft',?,coalesce(?,quotes),id,? FROM draft WHERE id=?",
                (json.dumps(body), json.dumps(quotes) if quotes else None, time.time(), number)).lastrowid
            self._move_repeats(number, new)
            # A split must also hold for the new version.
            self.db.execute("UPDATE draft SET body=json_insert(body,'$.not_same[#]',?) WHERE EXISTS("
                            "SELECT 1 FROM json_each(draft.body,'$.not_same') WHERE value=?)", (new, number))
            return new

    # Plans. The states are waiting, running, built, pushed, rejected and replaced.
    def add_plan(self, draft: int, body: dict) -> int:
        """Keep a plan. It replaces an older plan of the same draft that still waits."""
        now = time.time()
        with self.db:
            self.db.execute("UPDATE plan SET state='replaced', changed=? WHERE draft=? AND state='waiting'", (now, draft))
            return self.db.execute("INSERT INTO plan(draft,state,body,changed) VALUES(?,'waiting',?,?)",
                                   (draft, json.dumps(body), now)).lastrowid

    def _plan(self, where: str, value) -> dict | None:
        row = self.db.execute(f"SELECT * FROM plan WHERE {where}=?", (value,)).fetchone()
        return row and {"number": row["id"], "draft": row["draft"], "id": f"T-{row['draft']:04d}",
                        "state": row["state"], "card": row["card"], **json.loads(row["body"])}

    def plan(self, number: int) -> dict | None:
        return self._plan("id", number)

    def plan_by_card(self, card: int) -> dict | None:
        return self._plan("card", card)

    def set_plan_card(self, number: int, card: int) -> None:
        with self.db:
            self.db.execute("UPDATE plan SET card=? WHERE id=?", (card, number))

    def move_plan(self, number: int, old: str, new: str, result: dict | None = None) -> bool:
        """Move a plan from one state to the next. Return False when it is not in the old state."""
        with self.db:
            done = self.db.execute("UPDATE plan SET state=?, changed=? WHERE id=? AND state=?",
                                   (new, time.time(), number, old))
            if done.rowcount == 1 and result is not None:
                self.db.execute("UPDATE plan SET body=json_set(body,'$.result',json(?)) WHERE id=?",
                                (json.dumps(result), number))
        return done.rowcount == 1

    def stopped_builds(self) -> list[int]:
        """Return the plans whose build did not end, because the program stopped. They wait again."""
        rows = [row["id"] for row in self.db.execute("SELECT id FROM plan WHERE state='running'")]
        for number in rows:
            self.move_plan(number, "running", "waiting")
        return rows
