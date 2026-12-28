"""Combine small tasks into one, so that one session and one check do all of them (D-061). Standard library only.

The owner selects the tasks. No model is necessary: the program puts the work of each task in the first one, so nothing is
lost. A combined task has the state "duplicate", like a repeat, and its field "same" says that it is combined. The owner can
split it again.
"""
from __future__ import annotations

import re

import questions
from store import Store

# A split removes the items of the task from these lists, but not an item that a different part also has.
LISTS = ("done_when", "assumptions", "questions", "notes", "unclear", "english_faults", "findings", "suspects")
NOT_STATED = "Not stated."


def _block(draft: dict) -> str:
    """Return the work of a combined task, as a part of the text of the first task."""
    why = f"\nReason: {draft['why']}" if draft.get("why", NOT_STATED) != NOT_STATED else ""
    return f"\n\nAlso do this: {draft['title']}\n{draft['what']}{why}"


def _title(title: str, count: int) -> str:
    title = re.sub(r" \(\+\d+\)$", "", title)
    return f"{title} (+{count})" if count else title


def parts(store: Store, number: int) -> list[dict]:
    """Return the tasks that the owner combined into this one."""
    return [row for row in store.repeats(number) if row["draft"]["same"].get("combined") and row["draft"]["same"]["number"] == number]


def others(store: Store, row: dict) -> list[dict]:
    """Return the tasks that can go into this one. The tasks from the same chat are first."""
    if row["state"] != "draft":
        return []
    found = [other for other in store.open_drafts() if other["state"] == "draft" and other["number"] != row["number"]
             and other["draft"].get("repo", "") == row["draft"].get("repo", "")]
    return sorted(found, key=lambda other: other["batch"] != row["batch"])


def combine(store: Store, number: int, more: list[int]) -> tuple[int, str]:
    """Put the tasks `more` into a task. Return the number of its new version, or 0 and the reason."""
    row = store.draft(number)
    can = {other["number"]: other for other in others(store, row)} if row else {}
    more = list(dict.fromkeys(more))
    if not more or any(one not in can for one in more):
        return 0, "combine_closed"
    new = [can[one] for one in more]
    if any(one["draft"].get("missing") for one in (row, *new)):
        return 0, "combine_missing"
    # The text has all fields of a form. A later change of the form would lose the other parts, so the fields go away.
    draft = {key: value for key, value in row["draft"].items() if key not in ("form", "missing", "same")}
    given, place = questions.given(store, f"d{number}"), len(draft["questions"])
    for one in new:
        given |= {place + index: answer for index, answer in questions.given(store, f"d{one['number']}").items()}
        place += len(one["draft"]["questions"])
        draft["what"] += _block(one["draft"])
        for key in LISTS:
            if items := one["draft"].get(key):
                # Each question keeps its place, because the saved answers use it.
                draft[key] = draft.get(key, []) + [item for item in items if key == "questions" or item not in draft.get(key, [])]
    draft["important"] = any(one["draft"].get("important") for one in (row, *new))
    draft["in_english"] = all(one["draft"].get("in_english") for one in (row, *new))
    before = parts(store, number)
    draft["title"] = _title(draft["title"], len(before) + len(new))
    made = store.combine(number, draft, more, before[0]["draft"]["same"]["base"] if before else number)
    if not made:
        return 0, "combine_closed"
    for index, answer in given.items():
        questions.give(store, f"d{made}", index, answer["kind"], answer.get("text", ""))
    for one in (number, *more):
        questions.forget(store, f"d{one}")
    store.set_compared([made])  # The bot compared each part before.
    return made, ""


def split(store: Store, number: int) -> tuple[int, str]:
    """Open a combined task again, and take its work out of the first task. Return the new version of the first one, or 0
    and the reason."""
    part = store.draft(number)
    same = part["draft"].get("same", {})
    first = store.draft(same["number"]) if part["state"] == "duplicate" else None
    if first is None or first["state"] != "draft":
        return 0, "in_session" if first and first["state"] == "working" else "closed"
    draft, block = dict(first["draft"]), _block(part["draft"])
    if block not in draft["what"]:  # A model wrote the text again after a note of the owner.
        return 0, "rewritten"
    stay = [store.draft(same["base"]), *(one for one in parts(store, first["number"]) if one["number"] != number)]
    draft["what"] = draft["what"].replace(block, "", 1)
    for key in LISTS:
        kept = [item for one in stay for item in one["draft"].get(key, [])]
        gone = [item for item in part["draft"].get(key, []) if item not in kept]
        if key in draft:
            draft[key] = [item for item in draft[key] if item not in gone]
    draft["important"] = any(one["draft"].get("important") for one in stay)
    draft["title"] = _title(draft["title"], len(stay) - 1)
    made = store.take_out(number, first["number"], draft)
    if made:
        store.set_compared([made, number])  # The owner decided, so a new compare is not necessary.
    questions.forget(store, f"d{first['number']}")  # The questions have different places now.
    return made or 0, "" if made else "closed"


def is_part(row: dict | None) -> bool:
    return row is not None and row["state"] == "duplicate" and bool(row["draft"].get("same", {}).get("combined"))
