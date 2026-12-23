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
CREATE TABLE IF NOT EXISTS setting(name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.db = sqlite3.connect(folder / "intake.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)

    def close(self) -> None:
        self.db.close()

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

    def drafts(self, state: str | None = None) -> list[dict]:
        rows = self.db.execute(
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch "
            "WHERE ? IS NULL OR draft.state=? ORDER BY draft.id", (state, state))
        return [self._draft(row) for row in rows]

    @staticmethod
    def _draft(row: sqlite3.Row) -> dict:
        return {"number": row["id"], "id": f"T-{row['id']:04d}", "batch": row["batch"], "state": row["state"],
                "draft": json.loads(row["body"]), "quotes": json.loads(row["quotes"]), "card": row["card"],
                "commit": row["commit_id"]}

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
            return self.db.execute(
                "INSERT INTO draft(batch,state,body,quotes,replaces,changed) "
                "SELECT batch,'draft',?,coalesce(?,quotes),id,? FROM draft WHERE id=?",
                (json.dumps(body), json.dumps(quotes) if quotes else None, time.time(), number)).lastrowid
