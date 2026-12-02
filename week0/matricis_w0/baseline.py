"""Baseline metrics from the local transcripts of Claude Code and Codex.

No hooks are necessary: the transcripts already contain token usage and tool calls.
Claude Code: ~/.claude/projects/<project>/<session>.jsonl (+ <session>/subagents/*.jsonl).
Codex:       ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl.

Token fields are normalized:
  input_uncached = input that was not read from the prompt cache
  cache_read     = input read from the prompt cache
  cache_write    = input written to the prompt cache
For Codex, input_tokens includes cached tokens, so input_uncached = input_tokens - cached_input_tokens.
"""
from __future__ import annotations

import csv
import datetime as _dt
import json
import statistics
from pathlib import Path

from .common import WRITE_TOOLS, data_dir, norm_path, parse_iso

FIELDS = ["tool", "session_id", "source", "cwd", "started_at", "duration_min", "input_uncached",
          "output", "cache_read", "cache_write", "total", "tool_calls", "calls_before_first_edit",
          "edits", "subagent_files", "task"]


def _iter_json(path: Path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            try:
                yield json.loads(raw)
            except ValueError:
                continue


def _row(tool: str, session_id: str) -> dict:
    return {"tool": tool, "session_id": session_id, "source": "", "cwd": "", "started_at": "",
            "duration_min": 0.0, "input_uncached": 0, "output": 0, "cache_read": 0, "cache_write": 0,
            "total": 0, "tool_calls": 0, "calls_before_first_edit": "", "edits": 0,
            "subagent_files": 0, "task": "", "_first": None, "_last": None}


def _touch_time(row: dict, stamp: str | None) -> None:
    if not stamp:
        return
    try:
        at = parse_iso(stamp)
    except ValueError:
        return
    row["_first"] = at if row["_first"] is None else min(row["_first"], at)
    row["_last"] = at if row["_last"] is None else max(row["_last"], at)


def claude_sessions(root: Path, since: _dt.datetime) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    if not root.exists():
        return rows
    cutoff = since.timestamp()
    for path in root.rglob("*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        is_sub = path.parent.name == "subagents"
        session_id = path.parents[1].name if is_sub else path.stem
        row = rows.setdefault(session_id, _row("claude_code", session_id))
        if is_sub:
            row["subagent_files"] += 1
        seen_messages = set()
        for entry in _iter_json(path):
            if not row["cwd"] and entry.get("cwd") and not is_sub:
                row["cwd"] = norm_path(entry["cwd"])
            if entry.get("type") != "assistant":
                continue
            message = entry.get("message") or {}
            if message.get("model") == "<synthetic>":
                continue
            _touch_time(row, entry.get("timestamp"))
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and not is_sub:
                    row["tool_calls"] += 1
                    if block.get("name") in WRITE_TOOLS:
                        row["edits"] += 1
                        if row["calls_before_first_edit"] == "":
                            row["calls_before_first_edit"] = row["tool_calls"] - 1
            message_id = message.get("id")
            usage = message.get("usage")
            if not usage or message_id in seen_messages:
                continue  # One API message is split over many lines with the same usage.
            seen_messages.add(message_id)
            row["input_uncached"] += usage.get("input_tokens") or 0
            row["output"] += usage.get("output_tokens") or 0
            row["cache_read"] += usage.get("cache_read_input_tokens") or 0
            row["cache_write"] += usage.get("cache_creation_input_tokens") or 0
    return rows


def codex_sessions(root: Path, since: _dt.datetime) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    if not root.exists():
        return rows
    cutoff = since.timestamp()
    for path in root.rglob("rollout-*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        row = _row("codex", path.stem)
        usage = None
        for entry in _iter_json(path):
            kind = entry.get("type")
            payload = entry.get("payload") or {}
            _touch_time(row, entry.get("timestamp"))
            if kind == "session_meta":
                row["session_id"] = payload.get("id") or row["session_id"]
                row["cwd"] = norm_path(payload.get("cwd") or "")
                row["source"] = f"{payload.get('originator', '')}/{payload.get('source', '')}"
            elif kind == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info") or {}
                usage = info.get("total_token_usage") or usage
            elif kind == "response_item" and payload.get("type") in (
                    "function_call", "custom_tool_call", "local_shell_call"):
                row["tool_calls"] += 1
                text = json.dumps(payload.get("input") or payload.get("arguments") or "")
                if payload.get("name") == "apply_patch" or "apply_patch" in text or "*** Begin Patch" in text:
                    row["edits"] += 1
                    if row["calls_before_first_edit"] == "":
                        row["calls_before_first_edit"] = row["tool_calls"] - 1
        if usage:
            cached = usage.get("cached_input_tokens") or 0
            row["input_uncached"] = max((usage.get("input_tokens") or 0) - cached, 0)
            row["cache_read"] = cached
            row["cache_write"] = usage.get("cache_write_input_tokens") or 0
            row["output"] = usage.get("output_tokens") or 0
        rows[row["session_id"]] = row
    return rows


def load_tags(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return {row["session_id"]: row.get("task", "") for row in csv.DictReader(handle) if row.get("session_id")}


def tag(session_id: str, task: str) -> Path:
    path = data_dir() / "baseline-tasks.csv"
    new = not path.exists()
    with open(path, "a", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        if new:
            writer.writerow(["session_id", "task"])
        writer.writerow([session_id, task])
    return path


def _stats(values: list[float]) -> str:
    if not values:
        return "n=0"
    values = sorted(values)
    p75 = values[min(len(values) - 1, int(round(0.75 * (len(values) - 1))))]
    return f"n={len(values)} median={statistics.median(values):,.0f} p75={p75:,.0f}"


def summarize(rows: list[dict], title: str) -> list[str]:
    lines = [f"## {title}", ""]
    for tool in ("claude_code", "codex"):
        subset = [row for row in rows if row["tool"] == tool]
        if not subset:
            continue
        reads = sum(row["cache_read"] for row in subset)
        inputs = reads + sum(row["input_uncached"] + row["cache_write"] for row in subset)
        before = [float(row["calls_before_first_edit"]) for row in subset if row["calls_before_first_edit"] != ""]
        lines += [
            f"### {tool}",
            f"- Sessions: {len(subset)}; sessions with an edit: {sum(1 for row in subset if row['edits'])}",
            f"- Total tokens per session: {_stats([row['total'] for row in subset])}",
            f"- Output tokens per session: {_stats([row['output'] for row in subset])}",
            f"- Cache read share of input: {reads / inputs:.1%}" if inputs else "- Cache read share of input: n/a",
            f"- Tool calls before first edit: {_stats(before)}",
            f"- Wall-clock minutes (includes idle time): {_stats([row['duration_min'] for row in subset])}",
            "",
        ]
    return lines


def run(days: int, under: list[str]) -> str:
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
    home = Path.home()
    rows = list(claude_sessions(home / ".claude" / "projects", since).values())
    rows += list(codex_sessions(home / ".codex" / "sessions", since).values())
    prefixes = [norm_path(prefix).lower() for prefix in under]
    tags = load_tags(data_dir() / "baseline-tasks.csv")
    kept = []
    for row in rows:
        if row["_first"] is None or row["_first"] < since or row["tool_calls"] == 0:
            continue
        if prefixes and not any(row["cwd"].lower().startswith(prefix) for prefix in prefixes):
            continue
        row["started_at"] = row["_first"].isoformat(timespec="seconds")
        row["duration_min"] = round((row["_last"] - row["_first"]).total_seconds() / 60, 1)
        row["total"] = row["input_uncached"] + row["output"] + row["cache_read"] + row["cache_write"]
        row["task"] = tags.get(row["session_id"], "")
        kept.append(row)
    kept.sort(key=lambda row: row["started_at"])
    out = data_dir() / "baseline-sessions.csv"
    with open(out, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(kept)
    lines = ["# Matricis baseline", "", f"Window: last {days} days. Rows: {out}", ""]
    lines += summarize(kept, "All sessions with at least one tool call")
    tagged = [row for row in kept if row["task"]]
    if tagged:
        lines += summarize(tagged, f"Tagged baseline tasks ({len(tagged)} of 10)")
    else:
        lines += ["Tagged baseline tasks: none yet. Tag a session with: python w0.py baseline tag <session_id> \"<task>\"", ""]
    report = "\n".join(lines) + "\n"
    (data_dir() / "baseline.md").write_text(report, encoding="utf-8")
    return report
