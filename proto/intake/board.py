"""The state of all work, from the store only: each task and errand, and what the owner can do next. Standard library only."""
from __future__ import annotations

import time

from store import Store

RECENT_SECONDS = 7 * 86400
MOST_RECENT = 5
# What the owner can do next, in the order of the list. The other entries need nothing from the owner.
NEEDS_OWNER = ("answer", "approve_plan", "approve_errand", "push", "retry", "approve_task")


def questions(row: dict) -> list[dict]:
    """Return the open questions of a draft or of a plan."""
    return (row["plan"] if "plan" in row else row["draft"])["questions"]


def find(store: Store, key: str) -> dict | None:
    """Return the row of a key: "d2" is draft 2, "p2" is plan 2, and "n2" is errand 2."""
    get = {"d": store.draft, "p": store.plan, "n": store.errand}.get(key[:1])
    return get(int(key[1:])) if get and key[1:].isdigit() else None


def is_open(row: dict | None) -> bool:
    """True when the owner can still answer the questions of a draft or of a plan."""
    return row is not None and row["state"] == ("waiting" if "plan" in row else "draft")


def _task(store: Store, row: dict) -> dict:
    plan = store.newest_plan(row["number"]) if row["state"] == "approved" else None
    source = plan or row
    if plan and plan["state"] == "running":
        todo = "running"
    elif plan and plan["state"] == "built":
        todo = "push"
    elif any(item["blocking"] for item in questions(source)):
        todo = "answer"
    else:
        todo = "approve_plan" if plan else "approve_task"
    return {"key": f"p{plan['number']}" if plan else f"d{row['number']}", "id": row["id"], "title": row["draft"]["title"],
            "repo": row["draft"].get("repo", ""), "next": todo, "questions": len(questions(source)), "changed": source["changed"]}


def _errand(row: dict, todo: str) -> dict:
    return {"key": f"n{row['number']}", "id": row["id"], "title": row["title"], "repo": "", "next": todo,
            "questions": 1 if row.get("question") else 0, "changed": row["changed"]}


def open_work(store: Store) -> list[dict]:
    """Return the open tasks and errands. The ones that need the owner come first."""
    found = [_task(store, row) for row in store.open_drafts()]
    for state, todo in (("waiting", "approve_errand"), ("failed", "retry"), ("running", "running"), ("writing", "running")):
        for row in store.errands(state):
            asks = todo == "approve_errand" and not any(call["state"] == "open" for call in row.get("calls", []))
            found.append(_errand(row, "answer" if asks else todo))
    order = {name: place for place, name in enumerate(NEEDS_OWNER)}
    return sorted(found, key=lambda item: (order.get(item["next"], len(order)), -item["changed"]))


def closed_work(store: Store, now: float | None = None) -> list[dict]:
    """Return the tasks and errands that ended in the last days, newest first."""
    since = (now or time.time()) - RECENT_SECONDS
    found = [_errand(row, "done") for row in store.errands("done")]
    for row in store.drafts("approved"):
        plan = store.newest_plan(row["number"])
        if plan and plan["state"] == "pushed":
            found.append({**_task(store, row), "next": "done", "link": plan.get("pull_request", ""), "changed": plan["changed"]})
    return sorted((item for item in found if item["changed"] >= since), key=lambda item: -item["changed"])[:MOST_RECENT]
