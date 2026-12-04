"""Install or remove the week 0 hooks in the global settings of Claude Code and Codex.

- Makes a backup of each file before a change (<file>.matricis-bak-<time>).
- Idempotent: hooks that contain the marker are replaced, other hooks are kept.
- --dry-run prints the result and changes nothing.

Codex: new hooks do not run until you trust them. Open Codex CLI and run /hooks.
"""
from __future__ import annotations

import datetime as _dt
import json
import shutil
import sys
from pathlib import Path

MARKER = "w0.py\" hook"
CLAUDE_EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SessionEnd"]
CODEX_EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SessionEnd"]
TOOL_EVENTS = {"PreToolUse", "PostToolUse"}


def hook_command(tool: str) -> str:
    python = Path(sys.executable).as_posix()
    script = (Path(__file__).resolve().parents[1] / "w0.py").as_posix()
    return f"\"{python}\" -I -S \"{script}\" hook {tool}"  # -I: no code from cwd


def _strip(groups: list) -> list:
    kept = []
    for group in groups:
        hooks = [hook for hook in group.get("hooks", []) if MARKER not in str(hook.get("command", ""))]
        if hooks:
            group = dict(group, hooks=hooks)
            kept.append(group)
    return kept


def _apply(config: dict, events: list[str], handler_for, remove: bool) -> dict:
    hooks = config.setdefault("hooks", {})
    for event in events:
        groups = _strip(hooks.get(event, []))
        if not remove:
            group = {"hooks": [handler_for(event)]}
            if event in TOOL_EVENTS:
                group = {"matcher": "*", **group}
            groups.append(group)
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        config.pop("hooks")
    return config


def _claude_handler(event: str) -> dict:
    return {"type": "command", "command": hook_command("claude_code"), "timeout": 5}


def powershell_command(command: str) -> str:
    """Codex runs commandWindows in PowerShell. A line that starts with a quoted path is a string there, not a command.

    A path with no space needs no quotes. A quoted path with a space needs the call operator.
    """
    if not command.startswith('"') or '"' not in command[1:]:
        return command
    end = command.index('"', 1)
    path, tail = command[1:end], command[end + 1:]
    return f'& "{path}"{tail}' if " " in path else f"{path}{tail}"


def _codex_handler(event: str) -> dict:
    command = hook_command("codex")
    return {"type": "command", "command": command, "commandWindows": powershell_command(command),
            "timeout": 3 if event == "SessionEnd" else 5}


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8-sig").strip()
    return json.loads(text) if text else {}


def _write(path: Path, config: dict, dry_run: bool) -> str:
    text = json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    if dry_run:
        return f"--- {path} (dry run, not written)\n{text}"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, path.with_name(f"{path.name}.matricis-bak-{stamp}"))
    path.write_text(text, encoding="utf-8")
    return f"Wrote {path}"


def run(targets: list[str], remove: bool, dry_run: bool, home: Path | None = None) -> str:
    home = home or Path.home()
    out = []
    if "claude" in targets:
        path = home / ".claude" / "settings.json"
        out.append(_write(path, _apply(_load(path), CLAUDE_EVENTS, _claude_handler, remove), dry_run))
    if "codex" in targets:
        path = home / ".codex" / "hooks.json"
        out.append(_write(path, _apply(_load(path), CODEX_EVENTS, _codex_handler, remove), dry_run))
        if not remove and not dry_run:
            out.append("Codex: run /hooks in Codex CLI and trust the new hooks, or they will not run.")
    return "\n".join(out)
