"""Hook command for Claude Code and Codex.

Usage (as a hook command): python w0.py hook <claude_code|codex>

Rules:
- Fail open. The hook always exits 0 and writes nothing to stdout,
  so it cannot block or change the behaviour of the tool.
- Metadata only in events.jsonl. No prompt text, no file content,
  no tool output, no full shell commands.
- Full payloads go to payloads.jsonl only while spy mode is on
  (see "w0.py spy on"). Payloads contain prompts. Keep them private.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .common import (
    READ_TOOLS,
    SHELL_TOOLS,
    WRITE_TOOLS,
    append_jsonl,
    data_dir,
    find_repo_root,
    norm_path,
    now_iso,
    parse_iso,
)

SCHEMA_VERSION = 1
GIT_TIMEOUT_S = 2.0
MAX_SPY_STRING = 2000

# Phrases that show the user corrects a session that forgot a rule or context.
# Only the pattern id is stored, never the prompt text.
CORRECTION_PATTERNS = {
    "en_told": r"\bi (already |just )?(told|said|asked|mentioned)\b",
    "en_as_said": r"\b(as i (said|mentioned)|like i said)\b",
    "en_forgot": r"\byou (forgot|ignored|did not follow|didn'?t follow)\b",
    "en_remember": r"\bremember (that|the rule|what i)\b",
    "en_again_not": r"\b(do not|don'?t|stop) .{0,40}\bagain\b",
    "vi_told": r"(đã|da) (nói|noi|bảo|bao|dặn|dan)\b",
    "vi_repeat": r"(nhắc lại|nhac lai|nói lại|noi lai|lần trước|lan truoc)",
    "vi_forgot": r"(lại quên|lai quen|quên rồi|quen roi|sao lại|sao lai)",
}
_CORRECTION_RE = {key: re.compile(value, re.IGNORECASE) for key, value in CORRECTION_PATTERNS.items()}

_BASH_WRITE_RE = re.compile(
    r"(>|\bSet-Content\b|\bOut-File\b|\bAdd-Content\b|\bsed\s+-i|\brm\s|\bmv\s|\bcp\s"
    r"|\bRemove-Item\b|\bMove-Item\b|\bCopy-Item\b|\bNew-Item\b|\btee\b"
    r"|\bgit\s+(checkout|reset|restore|apply|stash|merge|rebase|pull)\b)",
    re.IGNORECASE,
)
_PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Update File|Add File|Delete File|Move to): (.+)$", re.MULTILINE)


def _command_text(tool_input) -> str:
    if isinstance(tool_input, dict):
        command = tool_input.get("command") or tool_input.get("cmd") or ""
    else:
        command = tool_input or ""
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    return str(command)


def extract_paths(tool_name: str, tool_input, cwd: str) -> list[str]:
    """Return the absolute, normalized paths that a write tool changes."""
    found: list[str] = []
    if isinstance(tool_input, dict):
        for key in ("file_path", "path", "notebook_path"):
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                found.append(value)
    text = _command_text(tool_input)
    if tool_name == "apply_patch" or "*** Begin Patch" in text:
        found.extend(match.strip() for match in _PATCH_PATH_RE.findall(text))
    result = []
    for value in found:
        path = Path(value)
        if not path.is_absolute() and cwd:
            path = Path(cwd) / path
        result.append(norm_path(os.path.normpath(str(path))))
    return sorted(set(result))


def correction_flags(prompt: str) -> list[str]:
    return [key for key, regex in _CORRECTION_RE.items() if regex.search(prompt or "")]


def git_snapshot(cwd: str) -> dict[str, list]:
    """Return {path: [status, mtime_ns, size]} for each dirty path in the worktree."""
    proc = subprocess.run(
        ["git", "-C", cwd, "status", "--porcelain=v1", "-z", "--untracked-files=normal"],
        capture_output=True,
        timeout=GIT_TIMEOUT_S,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        return {}
    top = find_repo_root(cwd) or norm_path(cwd)
    snapshot: dict[str, list] = {}
    entries = proc.stdout.decode("utf-8", errors="replace").split("\0")
    skip_next = False
    for entry in entries:
        if skip_next:
            skip_next = False
            continue
        if len(entry) < 4:
            continue
        status, rel = entry[:2], entry[3:]
        if status[0] in "RC":
            skip_next = True  # The next entry is the old name of a rename or copy.
        full = norm_path(os.path.join(top, rel))
        try:
            stat = os.stat(full)
            snapshot[full] = [status, stat.st_mtime_ns, stat.st_size]
        except OSError:
            snapshot[full] = [status, 0, -1]
    return snapshot


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", text)[:120]


def _state_file(session_key: str) -> Path:
    folder = data_dir() / "state"
    folder.mkdir(exist_ok=True)
    return folder / (_safe_name(session_key) + ".bash.json")


def current_phase() -> str:
    path = data_dir() / "phase.txt"
    try:
        return path.read_text(encoding="utf-8").strip() or "baseline"
    except OSError:
        return "baseline"


def spy_active() -> bool:
    path = data_dir() / "spy.json"
    try:
        until = json.loads(path.read_text(encoding="utf-8"))["until"]
        return parse_iso(now_iso()) < parse_iso(until)
    except (OSError, ValueError, KeyError):
        return False


def _trim(value):
    if isinstance(value, str):
        return value if len(value) <= MAX_SPY_STRING else value[:MAX_SPY_STRING] + "...[trimmed]"
    if isinstance(value, dict):
        return {key: _trim(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_trim(item) for item in value[:200]]
    return value


def build_event(tool: str, payload: dict) -> dict:
    event = payload.get("hook_event_name") or "unknown"
    cwd = payload.get("cwd") or ""
    tool_name = payload.get("tool_name") or ""
    tool_input = payload.get("tool_input")
    session_id = str(payload.get("session_id") or "")
    record = {
        "v": SCHEMA_VERSION,
        "at": now_iso(),
        "tool": tool,
        "event": event,
        "sid": f"{tool}:{session_id}",
        "cwd": norm_path(cwd),
        "repo": find_repo_root(cwd),
        "phase": current_phase(),
    }
    if payload.get("transcript_path"):
        record["tp"] = norm_path(payload["transcript_path"])
    if payload.get("source"):
        record["source"] = payload["source"]
    if tool_name:
        record["tn"] = tool_name
    if event == "UserPromptSubmit":
        prompt = payload.get("prompt") or payload.get("user_prompt") or ""
        record["plen"] = len(prompt)
        flags = correction_flags(prompt)
        if flags:
            record["corr"] = flags
    if tool_name in WRITE_TOOLS or (tool_name and "*** Begin Patch" in _command_text(tool_input)):
        record["paths"] = extract_paths(tool_name, tool_input, cwd)
    if tool_name in READ_TOOLS:
        target = None
        if isinstance(tool_input, dict):
            target = tool_input.get("file_path") or tool_input.get("path")
        if isinstance(target, str) and target:
            record["rpath"] = extract_paths("", {"path": target}, cwd)[0]
    if tool_name in SHELL_TOOLS and cwd:
        command = _command_text(tool_input)
        record["cmd_head"] = command.strip().split(" ", 1)[0][:40] if command.strip() else ""
        record["write_hint"] = bool(_BASH_WRITE_RE.search(command))
        key = f"{record['sid']}:{payload.get('tool_use_id') or 'last'}"
        state = _state_file(key)
        if event == "PreToolUse":
            state.write_text(json.dumps(git_snapshot(cwd)), encoding="utf-8")
        elif event == "PostToolUse":
            try:
                before = json.loads(state.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                before = None
            if before is not None:
                after = git_snapshot(cwd)
                changed = sorted(path for path, value in after.items() if before.get(path) != value)
                changed += sorted(path for path in before if path not in after)
                record["bash_changed"] = changed[:200]
                try:
                    state.unlink()
                except OSError:
                    pass
    return record



def run(argv: list[str]) -> int:
    try:
        tool = argv[0] if argv else "unknown"
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"unparsed": True}
        if not isinstance(payload, dict):
            payload = {"unparsed": True}
        folder = data_dir()
        if spy_active():
            append_jsonl(folder / "payloads.jsonl", {"tool": tool, "at": now_iso(), "payload": _trim(payload)})
        append_jsonl(folder / "events.jsonl", build_event(tool, payload))
    except Exception as error:  # Fail open: a logging tool must never break a session.
        try:
            with open(data_dir() / "hook-errors.log", "a", encoding="utf-8") as handle:
                handle.write(f"{now_iso()} {type(error).__name__}: {error}\n")
        except Exception:
            pass
    return 0
