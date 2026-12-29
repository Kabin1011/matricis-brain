"""Run the local `codex exec` command with pictures and a JSON schema. Standard library only.

The call uses the sign-in of Codex, so it draws from the plan limits. It needs no API key.
Codex has no option that removes its shell. Its sandbox limits the shell: it can read files, but it has no network and
it cannot write. This is weaker than the tools of `claude_cli`.
"""
from __future__ import annotations

import datetime
import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from claude_cli import ClaudeError, LimitError, media_type

_LIMIT = re.compile(r"usage limit|rate limit|out of (credits|quota)|quota exceeded|hit your .*limit", re.I)
_UNITS = {"day": 86400, "hour": 3600, "minute": 60, "second": 1}


def reset_time(text: str, now: float) -> float | None:
    """Return the time in a text such as "Try again in 3 days 4 hours" or "at Dec 27th, 2026 8:58 AM"."""
    text = " ".join(text.split())
    if found := re.search(r"\bin ((?:\d+ (?:day|hour|minute|second)s?[ ,]*(?:and )?)+)", text, re.I):
        parts = re.findall(r"(\d+) (day|hour|minute|second)", found[1].lower())
        return now + sum(int(count) * _UNITS[unit] for count, unit in parts)
    if found := re.search(r"\bat (?:([A-Z][a-z]{2})[a-z]* (\d{1,2})(?:st|nd|rd|th)?,? (\d{4}),? )?(\d{1,2}:\d\d) ?([AP]M)", text):
        month, day, year, clock, half = found.groups()
        today = datetime.datetime.fromtimestamp(now)
        date = f"{month} {day} {year}" if month else today.strftime("%b %d %Y")
        moment = datetime.datetime.strptime(f"{date} {clock} {half}", "%b %d %Y %I:%M %p")
        if not month and moment <= today:
            moment += datetime.timedelta(days=1)
        return moment.timestamp()
    return None


def command(exe: str, model: str, folder: Path, schema: Path, answer: Path, pictures: list[Path]) -> list[str]:
    return [exe, "exec", "--json", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
            "-c", 'approval_policy="never"',
            "--sandbox", "read-only", "-C", str(folder),
            "--output-schema", str(schema), "-o", str(answer), *(["-m", model] if model else []),
            *[part for picture in pictures for part in ("-i", str(picture))], "-"]


def parse(output: str, answer: str, now: float) -> tuple[dict, dict]:
    """Return the structured result and the usage numbers from the JSON lines and the answer file."""
    problem, usage, turns = "", {}, 0
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "turn.completed":
            turns, usage, problem = turns + 1, event.get("usage") or {}, ""
        elif event.get("type") in ("error", "turn.failed"):
            problem = str(event.get("message") or (event.get("error") or {}).get("message") or "unknown error")
    if _LIMIT.search(problem):
        raise LimitError(problem[:300], reset_time(problem, now))
    try:
        result = json.loads(answer)
    except ValueError:
        result = None
    if problem or not isinstance(result, dict):
        raise ClaudeError(f"Codex gave no structured result: {problem[:300]}".strip(" :"))
    cached = usage.get("cached_input_tokens", 0)
    return result, {"cost_usd": 0, "turns": turns, "input_tokens": usage.get("input_tokens", 0) - cached,
                    "output_tokens": usage.get("output_tokens", 0), "cache_read": cached}


def find_codex() -> str:
    """Return the path of the native program. The npm package on Windows puts a batch file in PATH.

    When a call takes too long, the bot must stop the program. It cannot do this through a batch file.
    """
    exe = shutil.which("codex")
    if not exe:
        raise ClaudeError("The codex command is not in PATH.")
    if exe.lower().endswith((".cmd", ".bat")):
        # npm can leave an old executable in a hidden folder after an update.
        root = Path(exe).parent / "node_modules" / "@openai"
        native = sorted(path for path in root.rglob("codex.exe")
                        if not any(part.startswith(".") for part in path.relative_to(root).parts))
        if not native:
            raise ClaudeError("The codex command is a batch file, and codex.exe is not beside it.")
        return str(native[0])
    return exe


def ask(system: str, text: str, pictures: list[bytes], schema: dict, *, model: str = "",
        folder: Path | None = None, timeout: int = 900) -> tuple[dict, dict]:
    """Run one call. The options are the same as in `claude_cli.ask`."""
    exe, start = find_codex(), time.time()
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        (root / "work").mkdir()
        (root / "schema.json").write_text(json.dumps(schema), encoding="utf-8")
        files = []
        for number, data in enumerate(pictures):
            files.append(root / f"{number}.{media_type(data).partition('/')[2]}")
            files[-1].write_bytes(data)
        call = command(exe, model, folder or root / "work", root / "schema.json", root / "answer.json", files)
        try:
            done = subprocess.run(call, input=f"{system}\n\n# Input\n\n{text}".encode(), capture_output=True,
                                  timeout=timeout, cwd=folder or root / "work")
        except subprocess.TimeoutExpired as error:
            raise ClaudeError(f"Codex did not stop in {timeout} s.") from error
        answer = root / "answer.json"
        written = answer.read_text(encoding="utf-8") if answer.is_file() else ""
    try:
        result, stats = parse(done.stdout.decode("utf-8", errors="replace"), written, time.time())
    except LimitError:
        raise
    except ClaudeError as error:
        detail = done.stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise ClaudeError(f"{error} {detail}".strip()) from error
    return result, dict(stats, seconds=round(time.time() - start, 1))
