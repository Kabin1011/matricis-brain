"""Run the local `claude -p` command with pictures and a JSON schema. Standard library only.

The call uses the sign-in of Claude Code, so it draws from the plan limits. It needs no API key.
The chat text and the pictures are untrusted. For this reason no call gets a tool that runs a command.
Most calls get no tools, or Read, Grep and Glob only. The session of a task also has Edit and Write, in its own folder.
Claude Code refuses these two until the owner approves the plan. The list of tools stays the same for the whole
session, because a different list makes the prompt cache useless. A call for an errand can reach the web or Notion, but
then it reads no files.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

READ_TOOLS = "Read,Grep,Glob"
WRITE_TOOLS = READ_TOOLS + ",Edit,Write"
PICTURES = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif"}


class ClaudeError(Exception):
    """The command failed or gave no usable result. `cost_usd` is the cost of the session until then."""
    cost_usd = 0.0


class BudgetError(ClaudeError):
    """The call reached its limit of cost."""


class SessionLost(ClaudeError):
    """Claude Code does not have the session any more, for example because it removes old ones."""


class LimitError(ClaudeError):
    """The plan has no quota now. `until` is the time of the reset, if known. `family` names one model only."""

    def __init__(self, text: str, until: float | None = None, family: str = ""):
        super().__init__(text)
        self.until, self.family = until, family


@dataclass(frozen=True)
class Reach:
    """What a call can reach outside its folder. Claude Code refuses all other tools without a question."""
    tools: str = ""  # Built-in tools, for example "WebSearch,WebFetch".
    allowed: tuple[str, ...] = ()
    denied: tuple[str, ...] = ()  # The model does not see these tools.
    settings: dict = field(default_factory=dict)
    server: str = ""  # Connector of claude.ai that the call needs.


@dataclass(frozen=True)
class Turn:
    """One turn of a session that stays open between the calls."""
    session: str
    resume: bool
    budget_usd: float  # For this turn only. Claude Code does not count the turns before it.
    unread: tuple[str, ...] = ()  # Paths that the session must not read, for example build output.


WEB = Reach(tools="WebSearch,WebFetch", allowed=("WebSearch", "WebFetch"))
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


def command(exe: str, model: str, system_file: str, schema: dict, tools: str, reach: Reach | None = None,
            settings_file: str = "", turn: Turn | None = None, write: bool = False) -> list[str]:
    limits = ["--restricted", "--strict-mcp-config"]
    keep = ["--no-session-persistence"]
    if turn:
        # Without "acceptEdits", nobody can permit a change of a file, so Claude Code refuses it.
        limits += ["--settings", settings_file, *(["--permission-mode", "acceptEdits"] if write else [])]
        keep = ["--resume" if turn.resume else "--session-id", turn.session, "--max-budget-usd", f"{turn.budget_usd:.2f}"]
    if reach:
        tools = reach.tools
        limits = ["--restricted", "--strict-mcp-config"] if not reach.server else []
        # Without the settings of the user, the call has no plugin, no hook and no permission of the user.
        limits += ["--setting-sources", "", "--settings", settings_file, "--permission-mode", "dontAsk"]
        limits += ["--allowedTools", ",".join(reach.allowed)] if reach.allowed else []
        limits += ["--disallowedTools", ",".join(reach.denied)] if reach.denied else []
    return [exe, "-p", "--model", model, "--system-prompt-file", system_file,
            "--json-schema", json.dumps(schema), "--tools", tools, *limits, "--disable-slash-commands", *keep,
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]


def _deny(folder: Path, path: str) -> str:
    """Return the rule that refuses one path of the folder.

    The rule needs the full path. A rule such as `api/**` also refuses each deeper folder with the name `api`.
    """
    full = Path(folder, path.strip("/\\")).resolve()
    drive = full.drive.rstrip(":").lower()  # Claude Code writes C:\\x as /c/x.
    return "Read(//" + "/".join([*([drive] if drive else []), *full.parts[1:]]) + ")"


def _spent(error: ClaudeError, final: dict | None) -> ClaudeError:
    error.cost_usd = (final or {}).get("total_cost_usd") or 0.0
    return error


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
    if final and final.get("subtype") == "error_max_budget_usd":
        raise _spent(BudgetError("The session reached its limit of cost."), final)
    text = str((final or {}).get("result"))
    if (final is None or final.get("is_error")) and (refused or _LIMIT.search(text)):
        kind = str((refused or {}).get("rateLimitType", "")) + ("" if refused else text.lower())
        family = next((name for name in ("opus", "sonnet") if name in kind), "")
        raise _spent(LimitError(text[:300] if final else "The plan has no quota.", (refused or {}).get("resetsAt"), family), final)
    if final is None:
        raise ClaudeError("The command gave no result line.")
    if final.get("is_error") or not isinstance(final.get("structured_output"), dict):
        raise _spent(ClaudeError(f"The command gave no structured result: {str(final.get('result'))[:300]}"), final)
    usage = final.get("usage", {})
    stats = {
        "cost_usd": final.get("total_cost_usd", 0), "turns": final.get("num_turns", 0),
        "seconds": round(final.get("duration_ms", 0) / 1000, 1),
        "input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0),
        "cache_read": usage.get("cache_read_input_tokens", 0),
        "cache_write": usage.get("cache_creation_input_tokens", 0),
    }
    return final["structured_output"], stats


def trace(output: str, server: str = "") -> list[dict]:
    """Return each tool call: the id, the tool, its input, the text of its result, and if it failed or was refused."""
    calls, order = {}, []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if server and event.get("type") == "system" and event.get("subtype") == "init":
            states = {item.get("name"): item.get("status") for item in event.get("mcp_servers", [])}
            if states.get(server) != "connected":
                raise ClaudeError(f"{server} is not connected ({states.get(server, 'not found')}). "
                                  "Connect it at https://claude.ai/customize/connectors with the account of Claude Code.")
        content = (event.get("message") or {}).get("content") if event.get("type") in ("assistant", "user") else None
        for part in content if isinstance(content, list) else []:
            if part.get("type") == "tool_use":
                call = {"id": part["id"], "tool": part["name"], "input": part["input"], "text": "", "failed": True}
                calls[part["id"]] = call
                order.append(call)
            elif part.get("type") == "tool_result" and part.get("tool_use_id") in calls:
                inner = part.get("content")
                text = inner if isinstance(inner, str) else "\n".join(str(item.get("text", "")) for item in inner or [])
                calls[part["tool_use_id"]].update(text=text, failed=bool(part.get("is_error")))
    return [call for call in order if call["tool"] != "StructuredOutput"]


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
        folder: Path | None = None, write: bool = False, timeout: int = 900, reach: Reach | None = None,
        turn: Turn | None = None) -> tuple[dict, dict]:
    """Run one call. With `folder`, the call can read the files in this folder. With `write`, it can change them.

    With `turn`, the call is a part of a session. Its cost in the statistics is the cost of the full session until now.

    With `reach`, the call can use the web or a connector, and the statistics have its tool calls in "trace".
    """
    exe = find_claude()
    tools = (WRITE_TOOLS if turn else READ_TOOLS) if folder else ""
    settings = reach.settings if reach else {}
    env = None
    if turn:
        settings = {"permissions": {"deny": [_deny(folder, path) for path in turn.unread]}}
        # The owner answers after some minutes or hours. One hour of cache costs 60 % more for each write, and the cache
        # is cold most of the time in any case.
        env = dict(os.environ, CLAUDE_CODE_PROMPT_CACHE_TTL="5m")
    with tempfile.TemporaryDirectory() as scratch:
        system_file = Path(scratch, "system.txt")
        system_file.write_text(system, encoding="utf-8")
        settings_file = Path(scratch, "settings.json")
        settings_file.write_text(json.dumps(settings), encoding="utf-8")
        # Without this variable, the call starts before the connector is ready, and the tools are then missing.
        if reach and reach.server:
            env = dict(os.environ, MCP_CONNECTION_NONBLOCKING="0")
        try:
            done = subprocess.run(
                command(exe, model, str(system_file), schema, tools, reach, str(settings_file), turn, write),
                input=user_message(text, pictures).encode("utf-8"), capture_output=True,
                timeout=timeout, cwd=folder or scratch, env=env)
        except subprocess.TimeoutExpired as error:
            raise ClaudeError(f"The command did not stop in {timeout} s.") from error
    output = done.stdout.decode("utf-8", errors="replace")
    try:
        calls = trace(output, reach.server) if reach else []
        result, stats = parse(output)
        return result, dict(stats, trace=calls) if reach else stats
    except (LimitError, BudgetError):
        raise
    except ClaudeError as error:
        detail = done.stderr.decode("utf-8", errors="replace").strip()[:300]
        lost = turn and "No conversation found" in f"{error} {detail}"
        new = (SessionLost if lost else ClaudeError)(f"{error} {detail}".strip())
        new.cost_usd = error.cost_usd
        raise new from error
