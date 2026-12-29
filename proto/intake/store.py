"""SQLite store for the inbox and the drafts. Standard library only.

The data is private. It stays in %USERPROFILE%\\.matricis\\intake, never in a repository.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import model

_SCHEMA = """
CREATE TABLE IF NOT EXISTS item(
  id INTEGER PRIMARY KEY, update_id INTEGER UNIQUE, text TEXT NOT NULL, picture BLOB,
  received REAL NOT NULL, batch INTEGER);
CREATE TABLE IF NOT EXISTS attachment(
  id INTEGER PRIMARY KEY, message INTEGER NOT NULL REFERENCES item(id), name TEXT NOT NULL, data BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS attachment_message ON attachment(message);
CREATE TABLE IF NOT EXISTS batch(
  id INTEGER PRIMARY KEY, created REAL NOT NULL, commit_id TEXT, messages TEXT NOT NULL,
  warnings TEXT NOT NULL, stats TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS draft(
  id INTEGER PRIMARY KEY, batch INTEGER NOT NULL REFERENCES batch(id), state TEXT NOT NULL,
  body TEXT NOT NULL, quotes TEXT NOT NULL, card INTEGER, replaces INTEGER, changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS plan(
  id INTEGER PRIMARY KEY, draft INTEGER NOT NULL REFERENCES draft(id), state TEXT NOT NULL,
  body TEXT NOT NULL, card INTEGER, changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS errand(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL,
  body TEXT NOT NULL, card INTEGER, changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS talk(
  id INTEGER PRIMARY KEY, update_id INTEGER UNIQUE, state TEXT NOT NULL,
  body TEXT NOT NULL, card INTEGER, changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS result(
  scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, made REAL NOT NULL, PRIMARY KEY(scope, key));
CREATE TABLE IF NOT EXISTS news(id INTEGER PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS setting(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conversation(
  id INTEGER PRIMARY KEY, request TEXT UNIQUE NOT NULL, task TEXT NOT NULL, repo TEXT NOT NULL,
  draft INTEGER NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL,
  answer TEXT DEFAULT '', activity TEXT DEFAULT '', state TEXT NOT NULL, thread TEXT DEFAULT '',
  changed REAL NOT NULL);
CREATE INDEX IF NOT EXISTS conversation_task ON conversation(task, repo, id);
"""

KEEP_RESULTS_SECONDS = 14 * 86400


def _body(draft: dict) -> str:
    return json.dumps({**draft, "size": model.size(draft)})


class Store:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.db = sqlite3.connect(folder / "intake.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        with self.db:  # A task from before D-045 that is not in a session has no size, or a size of the old plans, such as "S".
            for row in self.db.execute("SELECT id, body FROM draft WHERE state='draft' AND "
                                       "coalesce(json_extract(body,'$.size'),'') NOT IN ('small','medium','large')").fetchall():
                self.db.execute("UPDATE draft SET body=? WHERE id=?", (_body(json.loads(row["body"])), row["id"]))

    def close(self) -> None:
        self.db.close()

    # Results of finished steps. They stay only while the work waits for quota or stopped with the program.
    def result(self, scope: str, key: str):
        row = self.db.execute("SELECT value FROM result WHERE scope=? AND key=?", (scope, key)).fetchone()
        return json.loads(row["value"]) if row else None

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

    # Updates of Telegram that the bot did not work on yet. One thread writes them, a different thread does the work.
    def keep_news(self, updates: list[dict], offset: int) -> None:
        """Keep the updates and the number of the next one, in one transaction. Telegram can then delete them."""
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO news VALUES(?,?)",
                                [(update["update_id"], json.dumps(update)) for update in updates])
            if offset:
                self.db.execute("INSERT OR REPLACE INTO setting VALUES('offset',?)", (str(offset),))

    def news(self) -> list[dict]:
        return [json.loads(row["body"]) for row in self.db.execute("SELECT body FROM news ORDER BY id")]

    def has_news(self, number: int) -> bool:
        return self.db.execute("SELECT 1 FROM news WHERE id=?", (number,)).fetchone() is not None

    def drop_news(self, number: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM news WHERE id=?", (number,))

    # Inbox
    def add_item(self, text: str, picture: bytes | None, update_id: int | None = None, files=()) -> int:
        """Keep one message with its files (name and data). Return its number, also when the same update is in the store already."""
        with self.db:
            done = self.db.execute(
                "INSERT OR IGNORE INTO item(update_id,text,picture,received) VALUES(?,?,?,?)",
                (update_id, text, picture, time.time()))
            if done.rowcount != 1:
                return self.db.execute("SELECT id FROM item WHERE update_id=?", (update_id,)).fetchone()["id"]
            self.db.executemany("INSERT INTO attachment(message,name,data) VALUES(?,?,?)",
                                [(done.lastrowid, name, data) for name, data in files])
        return done.lastrowid

    def newest_item(self) -> int:
        return self.db.execute("SELECT coalesce(max(id),0) FROM item").fetchone()[0]

    def has_item(self, update_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM item WHERE update_id=?", (update_id,)).fetchone() is not None

    def waiting(self) -> list[sqlite3.Row]:
        """Return the messages of the inbox. `file` is the name of the first file of the message, or None."""
        return self.db.execute("SELECT *, (SELECT name FROM attachment WHERE message=item.id ORDER BY id LIMIT 1) AS file "
                               "FROM item WHERE batch IS NULL ORDER BY id").fetchall()

    def waiting_count(self) -> int:
        return self.db.execute("SELECT count(*) FROM item WHERE batch IS NULL").fetchone()[0]

    def close_items(self, items: list[int], batch: int | None = 0) -> None:
        """Take messages out of the inbox. Batch 0 is for messages that gave no draft. None puts them back."""
        with self.db:
            self.db.executemany("UPDATE item SET batch=? WHERE id=?", [(batch, item) for item in items])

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
                (batch, _body(body), json.dumps(quotes), now)).lastrowid for body, quotes in drafts]

    def draft(self, number: int) -> dict | None:
        row = self.db.execute(
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch WHERE draft.id=?",
            (number,)).fetchone()
        return self._draft(row) if row else None

    def open_drafts(self) -> list[dict]:
        """Return the drafts that wait, and the ones in a session of Claude Code."""
        rows = self.db.execute(
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch "
            "WHERE draft.state IN ('draft','working') ORDER BY draft.id")
        return [self._draft(row) for row in rows]

    def name_repo(self, name: str) -> None:
        """Give a repository to the drafts of an older version, which knew one repository only."""
        with self.db:
            self.db.execute("UPDATE draft SET body=json_set(body,'$.repo',?) WHERE coalesce(json_extract(body,'$.repo'),'')=''",
                            (name,))

    # Repeated requests. "same" in the body names the first task. With the state "duplicate" the draft is
    # joined to it. With the state "draft" it is only a possible repeat.
    def repeats(self, number: int) -> list[dict]:
        """Return the tasks that are joined to a task, and the ones that are joined to those."""
        rows = self.db.execute(
            "WITH RECURSIVE below(id) AS (SELECT id FROM draft WHERE state='duplicate' AND json_extract(body,'$.same.number')=? "
            "UNION SELECT draft.id FROM draft JOIN below ON json_extract(draft.body,'$.same.number')=below.id "
            "WHERE draft.state='duplicate') "
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch "
            "WHERE draft.id IN (SELECT id FROM below) ORDER BY draft.id", (number,))
        return [self._draft(row) for row in rows]

    # Tasks that the owner combined (combine.py). "base" in the field "same" is the first task before it had parts.
    def combine(self, number: int, body: dict, parts: list[int], base: int) -> int | None:
        """Replace a task with a version that has the work of other tasks too. All of this is one transaction."""
        with self.db:
            new = self._replace(number, body)
            for part in parts if new else ():
                same = json.dumps({"number": new, "base": base, "reason": "", "adds": [], "combined": True})
                self.db.execute("UPDATE draft SET state='duplicate', body=json_set(body,'$.same',json(?)), changed=? WHERE id=? AND state='draft'",
                                (same, time.time(), part))
        return new

    def take_out(self, part: int, number: int, body: dict) -> int | None:
        """Open a combined task again, and replace the first task with a version without its work."""
        with self.db:
            # The compare of the tasks must not join these two again.
            self.db.execute("UPDATE draft SET state='draft', body=json_set(json_remove(body,'$.same'),'$.not_same',"
                            "json_insert(coalesce(json_extract(body,'$.not_same'),json('[]')),'$[#]',?)), changed=? WHERE id=?",
                            (number, time.time(), part))
            return self._replace(number, body)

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

    def first_version(self, number: int) -> int:
        """Return the first version of a draft. It does not change when the task gets a new version."""
        return self.db.execute(
            "WITH RECURSIVE old(id, before) AS (SELECT id, replaces FROM draft WHERE id=:n UNION "
            "SELECT draft.id, draft.replaces FROM draft JOIN old ON draft.id=old.before) "
            "SELECT coalesce(min(id), :n) FROM old", {"n": number}).fetchone()[0]

    def last_version(self, number: int) -> int:
        """Return the newest version of a draft."""
        return self.db.execute(
            "WITH RECURSIVE new(id) AS (SELECT :n UNION SELECT draft.id FROM draft JOIN new ON draft.replaces=new.id) "
            "SELECT max(id) FROM new", {"n": number}).fetchone()[0]

    def task_id(self, number: int) -> str:
        """Return the id of a task. All versions of a task have the same id, and a new version uses no number."""
        place = self.db.execute("SELECT count(*) FROM draft WHERE replaces IS NULL AND id<=?",
                                (self.first_version(number),)).fetchone()[0]
        return f"T-{place:04d}"

    def draft_of(self, place: int) -> int | None:
        """Return the newest version of the task with this number. This is the opposite of `task_id`."""
        row = self.db.execute("SELECT id FROM draft WHERE replaces IS NULL ORDER BY id LIMIT 1 OFFSET ?",
                              (place - 1,)).fetchone() if place > 0 else None
        return self.last_version(row["id"]) if row else None

    def drafts(self, state: str | None = None) -> list[dict]:
        rows = self.db.execute(
            "SELECT draft.*, batch.commit_id FROM draft JOIN batch ON batch.id=draft.batch "
            "WHERE ? IS NULL OR draft.state=? ORDER BY draft.id", (state, state))
        return [self._draft(row) for row in rows]

    def _draft(self, row: sqlite3.Row) -> dict:
        body = json.loads(row["body"])
        if "same" in body:
            body["same"]["id"] = self.task_id(body["same"]["number"])
        return {"number": row["id"], "id": self.task_id(row["id"]), "batch": row["batch"], "state": row["state"],
                "draft": body, "quotes": json.loads(row["quotes"]), "card": row["card"],
                "changed": row["changed"],
                # A draft that the owner moved to a different repository has a commit of its own.
                "commit": body.get("commit") or row["commit_id"]}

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

    def decide(self, number: int, state: str, old: tuple[str, ...] = ("draft", "working")) -> bool:
        """Move a draft to its final state. Return False when its present state is not in `old`."""
        with self.db:
            done = self.db.execute("UPDATE draft SET state=?1, changed=?2 WHERE id=?3 AND state IN (SELECT value FROM json_each(?4))",
                                   (state, time.time(), number, json.dumps(old)))
        return done.rowcount == 1

    def start_work(self, number: int, session: str, size: str) -> None:
        """Keep the session of Claude Code that does the task."""
        with self.db:
            self.db.execute("UPDATE draft SET state='working', body=json_set(body,'$.session',?,'$.size',?), changed=? "
                            "WHERE id=? AND state IN ('draft','working')", (session, size, time.time(), number))

    def queue_check(self, number: int, changed: float, check: dict) -> bool:
        """Refuse an order if another check or decision changed the task."""
        with self.db:
            result = self.db.execute("UPDATE draft SET body=json_set(body,'$.verify',json(?)), changed=? "
                                     "WHERE id=? AND state='working' AND changed=?",
                                     (json.dumps(check), time.time(), number, changed))
        return result.rowcount == 1

    def return_to_work(self, number: int, check: dict, note: str) -> bool:
        """Keep the last check for comparison. Only a new work record can start the next check."""
        with self.db:
            result = self.db.execute(
                "UPDATE draft SET body=json_remove(json_set(body,'$.previous_check',json_extract(body,'$.verify'),"
                "'$.change_request',?), '$.verify'), changed=? WHERE id=? AND state='working' "
                "AND json_extract(body,'$.verify')=json(?)", (note, time.time(), number, json.dumps(check)))
        return result.rowcount == 1

    def set_verify(self, number: int, verify: dict) -> None:
        """Keep the state of the check of a finished work."""
        with self.db:
            self.db.execute("UPDATE draft SET body=json_set(body,'$.verify',json(?)), changed=? WHERE id=? AND state='working'",
                            (json.dumps(verify), time.time(), number))

    def _messages_of(self, rows: list[dict]) -> list[int]:
        """Return the messages with the pictures and the files of tasks. A form names its own ones. A chat gives all of them
        to each of its tasks."""
        items = []
        for row in rows:
            if "form" not in row["draft"]:
                items += [item["id"] for item in self.db.execute("SELECT id FROM item WHERE batch=? ORDER BY id", (row["batch"],))]
            items += row["draft"].get("pictures", [])
        return list(dict.fromkeys(items))

    def pictures_of(self, rows: list[dict]) -> tuple[bytes, ...]:
        return self.pictures(self._messages_of(rows))

    def files_of(self, rows: list[dict]) -> list[tuple[str, bytes]]:
        """Return the name and the data of each file of tasks."""
        return [(file["name"], file["data"]) for item in self._messages_of(rows) for file in
                self.db.execute("SELECT name, data FROM attachment WHERE message=? ORDER BY id", (item,))]

    def count_attached(self, number: int) -> tuple[int, int]:
        """Return the number of pictures and of files of a task."""
        marks = json.dumps(self._messages_of([self.draft(number), *self.repeats(number)]))
        return tuple(self.db.execute(
            "SELECT (SELECT count(*) FROM item WHERE picture IS NOT NULL AND id IN (SELECT value FROM json_each(?1))), "
            "(SELECT count(*) FROM attachment WHERE message IN (SELECT value FROM json_each(?1)))", (marks,)).fetchone())

    def replace(self, number: int, body: dict, quotes: list[str] | None = None) -> int | None:
        """Close a draft and add its new version. Return None when the draft is closed already."""
        with self.db:
            return self._replace(number, body, quotes)

    def _replace(self, number: int, body: dict, quotes: list[str] | None = None) -> int | None:
        done = self.db.execute(
            "UPDATE draft SET state='replaced', changed=? WHERE id=? AND state='draft'", (time.time(), number))
        if done.rowcount != 1:
            return None
        new = self.db.execute(
            "INSERT INTO draft(batch,state,body,quotes,replaces,changed) "
            "SELECT batch,'draft',?,coalesce(?,quotes),id,? FROM draft WHERE id=?",
            (_body(body), json.dumps(quotes) if quotes else None, time.time(), number)).lastrowid
        self._move_repeats(number, new)
        # A split must also hold for the new version.
        self.db.execute("UPDATE draft SET body=json_insert(body,'$.not_same[#]',?) WHERE EXISTS("
                        "SELECT 1 FROM json_each(draft.body,'$.not_same') WHERE value=?)", (new, number))
        return new

    # Plans of an older version (before D-043). There are no new ones.
    def open_plans(self) -> list[dict]:
        rows = self.db.execute("SELECT id, draft, body FROM plan WHERE state IN ('waiting','running','built') ORDER BY id")
        return [{"number": row["id"], "draft": row["draft"], "body": json.loads(row["body"])} for row in rows]

    def adopt_plan(self, plan: int, draft: int, fields: dict) -> bool:
        """Close a plan, open its task again, and put `fields` in the task."""
        with self.db:
            self.db.execute("UPDATE plan SET state='replaced' WHERE id=?", (plan,))
            done = self.db.execute("UPDATE draft SET state='draft', body=json_patch(body,?) WHERE id=? AND state='approved'",
                                   (json.dumps(fields), draft))
        return done.rowcount == 1

    def set_questions(self, number: int, questions: list[dict]) -> None:
        """Put clearer words in the questions of an open draft."""
        with self.db:
            self.db.execute("UPDATE draft SET body=json_set(body,'$.questions',json(?)) WHERE id=?", (json.dumps(questions), number))

    # Errands: work without a change of code. The kinds are research and notion. The states are running, waiting (for
    # the approval of the owner), writing, done, failed, rejected and replaced.
    def add_errand(self, kind: str, body: dict, state: str = "running") -> int:
        with self.db:
            return self.db.execute("INSERT INTO errand(kind,state,body,changed) VALUES(?,?,?,?)",
                                   (kind, state, json.dumps(body), time.time())).lastrowid

    # A correction of an errand makes a new row. Its field `first` has the number of the first row, so the id stays.
    def _errand(self, row: sqlite3.Row) -> dict:
        body = json.loads(row["body"])
        place = self.db.execute("SELECT count(*) FROM errand WHERE json_extract(body,'$.first') IS NULL AND id<=?",
                                (body.get("first", row["id"]),)).fetchone()[0]
        return {**body, "number": row["id"], "id": f"{row['kind'][0].upper()}-{place:04d}", "kind": row["kind"],
                "state": row["state"], "card": row["card"], "changed": row["changed"]}

    def errand(self, number: int) -> dict | None:
        row = self.db.execute("SELECT * FROM errand WHERE id=?", (number,)).fetchone()
        return row and self._errand(row)

    def errand_of(self, place: int) -> int | None:
        """Return the newest version of the errand with this number in its id."""
        row = self.db.execute("SELECT id FROM errand WHERE json_extract(body,'$.first') IS NULL ORDER BY id LIMIT 1 OFFSET ?",
                              (place - 1,)).fetchone() if place > 0 else None
        return row and self.db.execute("SELECT max(id) FROM errand WHERE id=:n OR json_extract(body,'$.first')=:n",
                                       {"n": row["id"]}).fetchone()[0]

    def errands(self, state: str) -> list[dict]:
        return [self._errand(row) for row in
                self.db.execute("SELECT * FROM errand WHERE state=? ORDER BY id DESC", (state,))]

    def errand_by_card(self, card: int) -> dict | None:
        row = self.db.execute("SELECT * FROM errand WHERE card=?", (card,)).fetchone()
        return row and self._errand(row)

    def set_errand_card(self, number: int, card: int) -> None:
        with self.db:
            self.db.execute("UPDATE errand SET card=? WHERE id=?", (card, number))

    def move_errand(self, number: int, old: str, new: str, **more) -> bool:
        """Move an errand to its next state, and add fields to its body. Return False when it is not in the old state."""
        with self.db:
            done = self.db.execute("UPDATE errand SET state=?, body=json_patch(body,?), changed=? WHERE id=? AND state=?",
                                   (new, json.dumps(more), time.time(), number, old))
        return done.rowcount == 1

    # Questions of the owner to Claude. The states are waiting, done and failed.
    def add_talk(self, body: dict, update_id: int | None = None) -> int:
        """Keep a question. Return 0 when the same update of Telegram is in the store already."""
        with self.db:
            done = self.db.execute("INSERT OR IGNORE INTO talk(update_id,state,body,changed) VALUES(?,'waiting',?,?)",
                                   (update_id, json.dumps(body), time.time()))
        return done.lastrowid if done.rowcount == 1 else 0

    @staticmethod
    def _talk(row: sqlite3.Row) -> dict:
        return {**json.loads(row["body"]), "number": row["id"], "state": row["state"], "card": row["card"], "changed": row["changed"]}

    def talk(self, number: int) -> dict | None:
        row = self.db.execute("SELECT * FROM talk WHERE id=?", (number,)).fetchone()
        return row and self._talk(row)

    def talk_by_card(self, card: int) -> dict | None:
        row = self.db.execute("SELECT * FROM talk WHERE card=?", (card,)).fetchone()
        return row and self._talk(row)

    def talks(self, limit: int = 20) -> list[dict]:
        """Return the newest questions, oldest first."""
        rows = self.db.execute("SELECT * FROM talk ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._talk(row) for row in reversed(rows)]

    def move_talk(self, number: int, state: str, **more) -> None:
        with self.db:
            self.db.execute("UPDATE talk SET state=?, body=json_patch(body,?), changed=? WHERE id=?",
                            (state, json.dumps(more), time.time(), number))

    def set_talk_card(self, number: int, card: int) -> None:
        with self.db:
            self.db.execute("UPDATE talk SET card=? WHERE id=?", (card, number))
