"""Run the local `claude -p` command with pictures and a JSON schema. Standard library only.

The call uses the sign-in of Claude Code, so it draws from the plan limits. It needs no API key.
The chat text and the pictures are untrusted. For this reason no call gets a tool that runs a command.
The steps before the approval of a plan get no tools, or Read, Grep and Glob only. The build step also gets
Edit and Write, in its own folder.
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

READ_TOOLS = "Read,Grep,Glob"
WRITE_TOOLS = READ_TOOLS + ",Edit,Write"
PICTURES = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif"}


class ClaudeError(Exception):
    """The command failed or gave no usable result."""


class LimitError(ClaudeError):
    """The plan has no quota now. `until` is the time of the reset, if known. `family` names one model only."""

    def __init__(self, text: str, until: float | None = None, family: str = ""):
        super().__init__(text)
        self.until, self.family = until, family


_LIMIT = re.compile(r"\b(usage|session|weekly|rate|opus|sonnet) limit|limit reached|hit your .*limit", re.I)


def media_type(data: bytes) -> str:
    for magic, name in PICTURES.items():
        if data.startswith(magic):
            return name
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ClaudeError("This file is not a PNG, JPEG, GIF or WebP picture.")


def user_message(text: str, pictures: list[bytes]) -> str:
    """Return one line of stream-json input."""
    content = [{"type": "image", "source": {"type": "base64", "media_type": media_type(data),
                                             "data": base64.b64encode(data).decode("ascii")}}
               for data in pictures]
    content.append({"type": "text", "text": text})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def command(exe: str, model: str, system_file: str, schema: dict, tools: str) -> list[str]:
    edit = ["--permission-mode", "acceptEdits"] if tools == WRITE_TOOLS else []
    return [exe, "-p", *edit, "--model", model, "--system-prompt-file", system_file,
            "--json-schema", json.dumps(schema), "--tools", tools,
            "--restricted", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]


def parse(output: str) -> tuple[dict, dict]:
    """Return the structured result and the usage numbers from the stream-json output."""
    final, refused = None, None
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            final = event
        elif isinstance(event, dict) and event.get("type") == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            refused = info if info.get("status") == "rejected" else None
    text = str((final or {}).get("result"))
    if (final is None or final.get("is_error")) and (refused or _LIMIT.search(text)):
        kind = str((refused or {}).get("rateLimitType", "")) + ("" if refused else text.lower())
        family = next((name for name in ("opus", "sonnet") if name in kind), "")
        raise LimitError(text[:300] if final else "The plan has no quota.", (refused or {}).get("resetsAt"), family)
    if final is None:
        raise ClaudeError("The command gave no result line.")
    if final.get("is_error") or not isinstance(final.get("structured_output"), dict):
        raise ClaudeError(f"The command gave no structured result: {str(final.get('result'))[:300]}")
    usage = final.get("usage", {})
    stats = {
        "cost_usd": final.get("total_cost_usd", 0), "turns": final.get("num_turns", 0),
        "seconds": round(final.get("duration_ms", 0) / 1000, 1),
        "input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0),
        "cache_read": usage.get("cache_read_input_tokens", 0),
        "cache_write": usage.get("cache_creation_input_tokens", 0),
    }
    return final["structured_output"], stats


def find_claude() -> str:
    """Return the path of the native program.

    The npm package on Windows puts a batch file in PATH. A batch file breaks the JSON schema
    argument, so use the program that the batch file starts.
    """
    exe = shutil.which("claude")
    if not exe:
        raise ClaudeError("The claude command is not in PATH.")
    if exe.lower().endswith((".cmd", ".bat")):
        native = Path(exe).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if not native.is_file():
            raise ClaudeError("The claude command is a batch file, and claude.exe is not beside it.")
        return str(native)
    return exe


def ask(system: str, text: str, pictures: list[bytes], schema: dict, *, model: str = "sonnet",
        folder: Path | None = None, write: bool = False, timeout: int = 900) -> tuple[dict, dict]:
    """Run one call. With `folder`, the call can read the files in this folder. With `write`, it can change them."""
    exe = find_claude()
    tools = (WRITE_TOOLS if write else READ_TOOLS) if folder else ""
    with tempfile.TemporaryDirectory() as scratch:
        system_file = Path(scratch, "system.txt")
        system_file.write_text(system, encoding="utf-8")
        try:
            done = subprocess.run(
                command(exe, model, str(system_file), schema, tools),
                input=user_message(text, pictures).encode("utf-8"), capture_output=True,
                timeout=timeout, cwd=folder or scratch)
        except subprocess.TimeoutExpired as error:
            raise ClaudeError(f"The command did not stop in {timeout} s.") from error
    try:
        return parse(done.stdout.decode("utf-8", errors="replace"))
    except LimitError:
        raise
    except ClaudeError as error:
        detail = done.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise ClaudeError(f"{error} {detail}".strip()) from error
