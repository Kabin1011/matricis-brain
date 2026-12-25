"""Data model of the intake prototype: JSON schemas, checks and text output. Standard library only.

A draft is a proposed task. The program checks each draft before the owner sees it:
  - each draft cites at least one message that exists,
  - each message that no draft uses is listed, so that no request disappears.
"""
from __future__ import annotations

TYPES = ("bug", "change", "investigate", "question")
# "working" is a task in a session of Claude Code. "approved" is only in the data of an older version: a task that is closed.
STATES = ("draft", "working", "done", "approved", "rejected", "replaced", "duplicate")

# A task with this number of results to check is large. Of two real tasks, the one with 7 cost 1.76 USD in one session with
# Opus, and the one with 13 cost 7.50 USD. The number is between them.
LARGE = 10

_TEXT = {"type": "string"}
_TEXTS = {"type": "array", "items": _TEXT}
_QUESTION = {
    "type": "object", "additionalProperties": False, "required": ["text", "why", "options", "send", "blocking"],
    "properties": {"text": _TEXT, "why": _TEXT, "options": _TEXTS, "send": _TEXT, "blocking": {"type": "boolean"}},
}
# Each prompt that writes questions has these rules. An old question has "text" and "blocking" only.
QUESTION_RULES = """The owner reads a question on a phone, away from the computer, and did not read the code. The fields of a question:
- "text": one question in simple Vietnamese, 25 words or fewer. Describe the screen and what a person does on it. Do not
  use names of files, functions, routes or commits. Write "bạn" for the owner and "người yêu cầu" for the requester, who saw
  the problem. Do not use the "m" and "t" of a chat. Do not put two questions in one: use options that cover both.
- "why": one short Vietnamese sentence that says what the answer changes in the work.
- "options": 2 to 4 possible answers in Vietnamese, 10 words or fewer each. Each one gives different work. Put the most
  probable one first. Use an empty list when the answer is a free text. Do not add "other" or "you decide".
- "send": the same question for the requester, in the language and the tone of the chat, so that the owner can send it.
  Quote the phrase that has two meanings.
- "blocking": true when the work cannot start without the answer."""


def _object(properties: dict) -> dict:
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}


EXTRACT_SCHEMA = _object({
    "messages": {"type": "array", "items": _object({
        "id": _TEXT,
        "sender": {"enum": ["requester", "owner", "unknown"]},
        "text": _TEXT,
        "picture": _TEXT,
        "cut": {"type": "boolean"},
    })},
    "drafts": {"type": "array", "items": _object({
        "title": _TEXT,
        "type": {"enum": list(TYPES)},
        "what": _TEXT,
        "why": _TEXT,
        "done_when": _TEXTS,
        "important": {"type": "boolean"},
        "evidence": _TEXTS,
        "assumptions": _TEXTS,
        "questions": {"type": "array", "items": _QUESTION},
    })},
})

def check_extract(result: dict) -> list[str]:
    """Return the warnings for an extraction. An empty list means that all messages are used."""
    warnings = []
    ids = [message["id"] for message in result["messages"]]
    if len(ids) != len(set(ids)):
        warnings.append("Two messages have the same id.")
    used = set()
    for number, draft in enumerate(result["drafts"], 1):
        good = [ref for ref in draft["evidence"] if ref in ids]
        if not good:
            warnings.append(f"Draft {number} cites no message that exists.")
        draft["evidence"] = good
        used.update(good)
    for message in result["messages"]:
        if message["id"] not in used and message["sender"] != "owner":
            warnings.append(f"No draft uses this message: {message['text'] or message['picture']}")
        if message["cut"]:
            warnings.append(f"This message is cut in the picture: {message['text']}")
    return warnings


def quotes(draft: dict, messages: list[dict]) -> list[str]:
    """Return the source messages of a draft, in chat order."""
    return [message["text"] or f"[{message['picture']}]"
            for message in messages if message["id"] in draft["evidence"]]


def size(draft: dict) -> str:
    """Return the size of a task. It selects the model (D-049): "medium" is a small task that is important."""
    if len(draft.get("done_when", [])) >= LARGE:
        return "large"
    return "medium" if draft.get("important") else "small"


def bullets(items: list[str]) -> list[str]:
    return [f"- {item}" for item in items] or ["- None."]
