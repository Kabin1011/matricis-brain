"""Shared helpers for the week 0 tools. Standard library only."""
from __future__ import annotations

import datetime as _dt
import json
import os
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover - the tools target Windows, but tests can run elsewhere.
    import fcntl

WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"}
SHELL_TOOLS = {"Bash", "PowerShell", "shell", "exec_command", "local_shell"}
READ_TOOLS = {"Read", "Grep", "Glob", "LS", "NotebookRead"}


def data_dir() -> Path:
    """Return the private data folder. It is never inside the repository."""
    root = os.environ.get("MATRICIS_W0_HOME")
    path = Path(root) if root else Path.home() / ".matricis" / "week0"
    path.mkdir(parents=True, exist_ok=True)
    return path


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


def parse_iso(text: str) -> _dt.datetime:
    text = text.replace("Z", "+00:00")
    value = _dt.datetime.fromisoformat(text)
    if value.tzinfo is None:
        value = value.replace(tzinfo=_dt.timezone.utc)
    return value


def norm_path(path: str) -> str:
    """Normalize a path: forward slashes, lower-case drive, no trailing slash."""
    if not path:
        return ""
    value = str(path).replace("\\", "/")
    if len(value) > 1 and value[1] == ":":
        value = value[0].lower() + value[1:]
    if len(value) > 3:
        value = value.rstrip("/")
    return value


def find_repo_root(start: str) -> str:
    """Walk up from start to the folder that contains .git. Return '' if none."""
    if not start:
        return ""
    current = Path(start)
    for candidate in [current, *current.parents]:
        if (candidate / ".git").exists():
            return norm_path(str(candidate))
    return ""


def append_jsonl(path: Path, record: dict, timeout_s: float = 0.25) -> None:
    """Append one JSON line. Use a file lock so that parallel hooks do not interleave."""
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    deadline = time.monotonic() + timeout_s
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+b") as lock:
        while True:
            try:
                lock.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.01)
        try:
            with open(path, "ab") as handle:
                handle.write(line)
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def read_jsonl(path: Path):
    if not path.exists():
        return
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                yield json.loads(raw)
            except ValueError:
                continue
