"""The state of all work, from the store only: each task and errand, and what the owner can do next. Standard library only."""
from __future__ import annotations

import time

from store import Store

RECENT_SECONDS = 7 * 86400
MOST_RECENT = 5
# What the owner can do next, in the order of the list. The other entries need nothing from the owner.
NEEDS_OWNER = ("session_waits", "answer", "open", "approve_errand", "retry")
OPEN = ("draft", "working")  # "working" is a task in a session of Claude Code.
CLOSED = ("done", "rejected")


def questions(row: dict) -> list[dict]:
    """Return the open questions of a draft."""
    return row["draft"]["questions"]


def find(store: Store, key: str) -> dict | None:
    """Return the row of a key: "d2" is draft 2, and "n2" is errand 2."""
    get = {"d": store.draft, "n": store.errand}.get(key[:1])
    return get(int(key[1:])) if get and key[1:].isdigit() else None


def is_open(row: dict | None) -> bool:
    """True when the owner can still answer the questions of a draft."""
    return row is not None and row["state"] == "draft"


def can_open(row: dict) -> bool:
    """True when the owner can open a session for a task. The session of a closed task can continue."""
    return row["state"] in OPEN or (row["state"] in CLOSED and bool(row["draft"].get("session")))


def _task(row: dict, now: dict | None = None) -> dict:
    """`now` is what the app says about the session of the task (`sessions.states`)."""
    blocked = any(item["blocking"] for item in questions(row))
    todo = {"working": "in_session", "done": "done"}.get(row["state"], "answer" if blocked else "open")
    if todo == "in_session" and now and now["column"] == "waiting":
        todo = "session_waits"
    return {"key": f"d{row['number']}", "id": row["id"], "title": row["draft"]["title"], "repo": row["draft"].get("repo", ""),
            "next": todo, "questions": len(questions(row)) if row["state"] == "draft" else 0, "changed": row["changed"],
            "now": now["note"] if now and row["state"] == "working" else ""}


def _errand(row: dict, todo: str) -> dict:
    return {"key": f"n{row['number']}", "id": row["id"], "title": row["title"], "repo": "", "next": todo,
            "questions": 1 if row.get("question") else 0, "changed": row["changed"]}


def open_work(store: Store, sessions: dict | None = None) -> list[dict]:
    """Return the open tasks and errands. The ones that need the owner come first. For `sessions`, see `sessions.states`."""
    found = [_task(row, (sessions or {}).get(row["id"])) for row in store.open_drafts()]
    for state, todo in (("waiting", "approve_errand"), ("failed", "retry"), ("running", "running"), ("writing", "running")):
        for row in store.errands(state):
            asks = todo == "approve_errand" and not any(call["state"] == "open" for call in row.get("calls", []))
            found.append(_errand(row, "answer" if asks else todo))
    order = {name: place for place, name in enumerate(NEEDS_OWNER)}
    return sorted(found, key=lambda item: (order.get(item["next"], len(order)), -item["changed"]))


def closed_work(store: Store, now: float | None = None) -> list[dict]:
    """Return the tasks and errands that ended in the last days, newest first."""
    since = (now or time.time()) - RECENT_SECONDS
    found = [_errand(row, "done") for row in store.errands("done")] + [_task(row) for row in store.drafts("done")]
    return sorted((item for item in found if item["changed"] >= since), key=lambda item: -item["changed"])[:MOST_RECENT]
