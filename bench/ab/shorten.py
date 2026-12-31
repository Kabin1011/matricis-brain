"""Make the output of tests, builds and `git diff` short before it goes into the prompt. Standard library only.

This is a PostToolUse hook of Claude Code for the A/B test of step 2 of the token research. Matricis does not install it.
Claude Code runs PostToolUse only after a command that ends without an error, and it permits no change of the output of a
command that fails. So the agent always gets the full output of a failed command.

The full text goes to a file in the folder SHORTEN_DIR, and the short text names this file. The hook fails open: with an
error it writes nothing, and the agent gets the full output.

Use in the settings: {"PostToolUse": [{"matcher": "Bash|PowerShell", "hooks": [{"type": "command", "command": "python shorten.py"}]}]}
"""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path

SMALL = 2000  # Characters. A shorter output does not change.
WORTH = .75  # The short text must be smaller than this part of the full text.
HEAD, TAIL, AROUND, MOST = 3, 15, 2, 120  # Lines.
TESTS = re.compile(r"\b(npm|npx|pnpm|yarn|vitest|jest|pytest|unittest|cargo|tsc|eslint|playwright|supabase|gradle|mvn|make)\b")
DIFF = re.compile(r"\bgit\b[^|;&]*\b(diff|show)\b")
BAD = re.compile(r"fail|error|warn|panic|exception|assert|not ok|✗|✘|×|❌|expected|received|TS\d{4}|:\d+:\d+", re.I)
MADE = re.compile(r"(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|Cargo\.lock|\.snap|\.min\.(js|css)|\.map)$")
COLOR = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def kind(command: str) -> str:
    """Return "diff", "tests" or "" for a command that this hook does not change."""
    return "diff" if DIFF.search(command) else "tests" if TESTS.search(command) else ""


def short_tests(text: str) -> str:
    """Keep the first lines, the last lines and the lines about a fault."""
    lines = COLOR.sub("", text).replace("\r\n", "\n").split("\n")
    count = len(lines)
    keep = set(range(min(HEAD, count))) | set(range(max(0, count - TAIL), count))
    for number, line in enumerate(lines):
        if BAD.search(line) and len(keep) < MOST:
            keep |= set(range(max(0, number - AROUND), min(count, number + AROUND + 1)))
    made, last = [], -1
    for number in sorted(keep):
        if number > last + 1:
            made.append(f"[{number - last - 1} lines not shown]")
        made.append(lines[number][:400])
        last = number
    return "\n".join(made)


def short_diff(text: str) -> str:
    """Keep each changed line. Remove the lines that did not change, and the content of files that a program makes."""
    made, skip, inside = [], False, False
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("diff --git "):
            skip, inside = bool(MADE.search(line.strip().strip('"'))), False
            made.append(line + (" [a program makes this file; the change is not shown]" if skip else ""))
        elif skip or line.startswith(("index ", "similarity index")):
            continue
        elif line.startswith("@@"):
            inside = True
            made.append(line)
        elif not inside or line[:1] in ("+", "-", "\\"):
            made.append(line)
    return "\n".join(made)


def shorten(command: str, text: str) -> str | None:
    """Return the short text, or None if the text must not change."""
    form = kind(command)
    if not form or len(text) <= SMALL:
        return None
    if form == "diff" and "diff --git " not in text:  # For example `git diff --stat`, or a diff in a pipe.
        return None
    made = short_diff(text) if form == "diff" else short_tests(text)
    return made if len(made) < WORTH * len(text) else None


def note(form: str, path: str) -> str:
    what = "Lines without a change are not shown." if form == "diff" else "Only the start, the end and the lines about faults are shown."
    return f"[Shortened. {what} Full output: {path}]\n"


def answer(event: dict, folder: Path) -> dict | None:
    """Return the answer of the hook, or None if the output does not change."""
    command, response = str((event.get("tool_input") or {}).get("command", "")), event.get("tool_response")
    if not isinstance(response, dict) or response.get("isImage") or not isinstance(response.get("stdout"), str):
        return None
    made = shorten(command, response["stdout"])
    if made is None:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex[:12]}.txt"
    path.write_text(response["stdout"], encoding="utf-8")
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                   "updatedToolOutput": {**response, "stdout": note(kind(command), path.as_posix()) + made}}}


def main() -> None:
    try:
        made = answer(json.loads(sys.stdin.buffer.read().decode("utf-8")), Path(os.environ["SHORTEN_DIR"]))
        if made:
            sys.stdout.buffer.write(json.dumps(made).encode("ascii"))
    except Exception:  # The hook must never stop the work of the agent.
        pass


if __name__ == "__main__":
    main()
