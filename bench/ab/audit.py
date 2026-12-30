"""Find where the cost of real Claude Code sessions goes, and the most that each kind of saving can give.

The program reads the local session logs of Claude Code. It calls no model, changes no file and has no network access.
The output has counts and sums only: no path, no prompt, no code and no command.
Standard library only. The costs are at API prices, so they are not a bill.

Usage:
  python bench/ab/audit.py [--days 30] [--logs FOLDER]
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import random
import re
import statistics
import time
from pathlib import Path

import shorten

# USD for one million tokens: input, output, cache read. Source: the price page of Anthropic, 2026-12-30.
PRICES = {"fable-5-2": (8, 40, .2), "fable": (10, 50, 1), "opus-5-6": (4, 20, .2), "opus-5-5": (4, 20, .2), "opus": (5, 25, .5),
          "sonnet-5-6": (2, 10, .1), "sonnet-5-5": (2, 10, .1), "sonnet-5": (2, 10, .2), "sonnet": (3, 15, .3),
          "haiku-5-5": (.1, .5, .01), "haiku": (1, 5, .1)}
SHORT, LONG = 1.25, 2.0  # Price of a cache write against the input price, for 5 minutes and for 1 hour.
FIVE_MINUTES, HOUR = 300, 3600
# "cut" is the text that shorten.py would remove from the output of a command. "cut_failed": the command failed, so the hook
# cannot change its output.
PARTS = ("start", "tools", "output", "other", "cut_tests", "cut_diff", "cut_failed")
LOOK = re.compile(r"^\s*(cd [^&;|]+&& *)?(rg|grep|ls|cat|head|tail|sed -n|find|git (log|show|diff|status|grep|ls-files)|wc|tree"
                  r"|Get-Content|Get-ChildItem|Select-String)\b")
PING = 55 * 60  # A small call in this interval keeps a cache of 1 hour.
CUT = ("cut_tests", "cut_diff")
CAPS = (3, 8, 12, 24)  # Hours after which the small calls stop.
BIG = 8000  # Characters.
CONVERSATION = "Treat task data and prior replies as context"
HANDED = re.compile(r"Do task T-\d+ in this repository\. It comes from a work chat")
CHECK = re.compile(r"You check the finished work of a different agent|A different agent worked on this task and made no commit")
TEST = re.compile(r"[\\/-]ab[\\/-]|compare|trial|[\\/]Temp[\\/]", re.I)


def price(model):
    return next((value for name, value in PRICES.items() if name in model), None)


def seconds(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def size_of(content):
    """Return the characters of a tool result. A picture counts as 4,500 characters."""
    if isinstance(content, str):
        return len(content)
    return sum(4500 if b.get("type") == "image" else len(b.get("text", "")) for b in content or [] if isinstance(b, dict))


def looks(block):
    """Say if a tool call only reads."""
    name, value = block.get("name", ""), block.get("input") or {}
    if name in ("Read", "Grep", "Glob", "LS"):
        return True
    return name in ("Bash", "PowerShell") and bool(LOOK.match(str(value.get("command", ""))))


def label(block):
    """Return the name of a tool. A shell command also gets its type."""
    name = block["name"]
    if name not in ("Bash", "PowerShell"):
        return "mcp" if name.startswith("mcp__") else name
    command = str((block.get("input") or {}).get("command", ""))
    return "shell: " + ("tests and builds" if shorten.TESTS.search(command) else "git diff or show" if re.search(r"\bgit\b.*\b(diff|show)\b", command)
                        else "read or search" if LOOK.match(command) else "other")


def kind_of(path, first, folder):
    if "subagents" in path.parts or path.name.startswith("agent-"):
        return "subagent"
    if CONVERSATION in first:
        return "matricis conversation"
    if CHECK.search(first):
        return "matricis check"
    if HANDED.search(first):
        return "matricis task session"
    return "test run" if TEST.search(folder) else "normal session"


def read(path, seen):
    """Return the calls of one session in their order, and what came between them."""
    calls, by_id, names = [], {}, {}
    waiting, big, asked, first, folder = collections.Counter(), 0, None, None, ""
    commands, cut = {}, collections.Counter()
    with path.open(encoding="utf-8", errors="replace") as file:
        for line in file:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            message = row.get("message")
            if not isinstance(message, dict) or "timestamp" not in row:
                continue
            at, content = seconds(row["timestamp"]), message.get("content") or []
            folder = folder or row.get("cwd") or ""
            if row.get("type") == "user":
                asked = at
                if first is None and not row.get("isMeta"):
                    first = text_of(content)
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        size = size_of(block.get("content"))
                        waiting[names.get(block.get("tool_use_id"), "?")] += size
                        big += size if size > BIG else 0
                        command, text = commands.get(block.get("tool_use_id"), ""), text_of(block.get("content") or "")
                        made = shorten.shorten(command, text) if command else None
                        if made is not None:
                            saved = size - len(made) - len(shorten.note(shorten.kind(command), "x" * 80))
                            cut["cut_failed" if block.get("is_error") else f"cut_{shorten.kind(command)}"] += max(0, saved)
                continue
            usage, key = message.get("usage"), message.get("id")
            if row.get("type") != "assistant" or not usage or not key or not price(message.get("model") or ""):
                continue
            call = by_id.get(key)
            if call is None:
                if key in seen:  # A copy of a session has the old calls again.
                    waiting.clear()
                    cut.clear()
                    big = 0
                    continue
                call = by_id[key] = {"at": at, "asked": asked or at, "model": message["model"], "results": dict(waiting), "big": big, "cut": dict(cut),
                                     "text": 0, "tool": 0, "used": [], "out": 0}
                waiting.clear()
                cut.clear()
                big = 0
                calls.append(call)
            made = usage.get("cache_creation") or {}
            write = usage.get("cache_creation_input_tokens") or 0
            long = made.get("ephemeral_1h_input_tokens") or 0
            call.update(end=at, input=usage.get("input_tokens") or 0, read=usage.get("cache_read_input_tokens") or 0,
                        long=long, short=max(0, write - long), out=max(call["out"], usage.get("output_tokens") or 0))
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "text":
                    call["text"] += len(block["text"])
                elif block.get("type") == "tool_use":
                    names[block["id"]] = label(block)
                    commands[block["id"]] = str((block.get("input") or {}).get("command", ""))
                    call["tool"] += len(json.dumps(block.get("input") or {}))
                    call["used"].append((block["name"], looks(block)))
    seen.update(by_id)
    calls.sort(key=lambda c: c["at"])
    return calls, kind_of(path, first or "", folder)


def study(calls, total):
    """Add one session to `total`. Each token in the prompt gets its part of each read and each write."""
    parts, last, kept_out = dict.fromkeys(PARTS, 0.0), None, 0
    edited = False
    cost_of_session = 0.0
    was = (total["five"], total["five_worst"], sum(total["part"][name] for name in CUT), len(total["waits"]))
    run = 0
    for call in calls:
        inp, out, hit = price(call["model"])
        if "haiku-5-5" in call["model"] and call["read"] + call["long"] + call["short"] + call["input"] > 100_000:
            inp, out, hit = inp * 5, out * 5, hit * 5
        prompt = call["input"] + call["read"] + call["long"] + call["short"]
        written = call["long"] * LONG * inp + call["short"] * SHORT * inp + call["input"] * inp
        fresh = call["long"] + call["short"] + call["input"]
        before = sum(parts.values())
        new = prompt - before
        if last is None:
            grown = {"start": prompt}
        elif new < -.3 * before:  # The history was made shorter.
            total["compactions"] += 1
            start = min(parts["start"], prompt)
            parts, grown = {**dict.fromkeys(PARTS, 0.0), "start": start}, {"other": prompt - start}
        else:
            new = max(0, new)
            mine = min(new, kept_out)
            rest, characters = new - mine, sum(call["results"].values())
            grown = {"output": mine, "tools" if characters else "other": rest}
            if characters:
                total["fit_tokens"] += rest
                total["fit_characters"] += characters
                total["big"] += call["big"]
                for part, size in call["cut"].items():
                    grown[part] = rest * size / characters
                    grown["tools"] -= grown[part]
                for name, size in call["results"].items():
                    total["by_tool"][name] += rest * size / characters
        added = sum(grown.values())
        # A write that is larger than the new text is a second write of old text: the cache was lost.
        again = max(0.0, fresh - added)
        unit = written / fresh if fresh else 0
        share = {}
        for part in PARTS:
            old = parts[part] / before if before else 0
            share[part] = call["read"] * hit * (old if before else part == "start") + again * unit * old
            share[part] += min(fresh, added) * unit * (grown.get(part, 0) / added if added else 0)
            total["part"][part] += share[part]
        gap = call["asked"] - last["end"] if last else None
        if last and again > 2000:
            cause = "model change" if last["model"] != call["model"] else "after 1 hour" if gap > HOUR else \
                "5 minutes to 1 hour" if gap > FIVE_MINUTES else "below 5 minutes"
            total["lost"][cause] += again * unit
            total["lost_count"][cause] += 1
            if cause == "after 1 hour":
                total["waits"].append((gap, before, again * unit, before * hit))
        if last:
            total["gaps"]["over 1 hour" if gap > HOUR else "5 minutes to 1 hour" if gap > FIVE_MINUTES else "below 5 minutes"] += 1
        else:
            total["first"].append(prompt)
            total["first_read"].append(call["read"])
            total["first_cost"] += call["read"] * hit + written
        output = call["out"] * out
        cost = call["read"] * hit + written + output
        # The same call with a cache of 5 minutes. `worst`: the first call finds no cache of another session.
        warm = gap is not None and gap <= FIVE_MINUTES
        total["five"] += output + (call["read"] * hit + fresh * SHORT * inp if warm or not last else prompt * SHORT * inp)
        total["five_worst"] += output + (call["read"] * hit + fresh * SHORT * inp if warm else prompt * SHORT * inp)
        said, asked = call["text"] / 4, call["tool"] / 3.5
        scale = min(1.0, call["out"] / (said + asked)) if said + asked else 0
        total["out"]["text"] += said * scale * out
        total["out"]["tool calls"] += asked * scale * out
        total["out"]["thinking and other"] += output - (said + asked) * scale * out
        only_look = bool(call["used"]) and all(look for _, look in call["used"])
        if not edited:
            total["before_edit"] += cost
            total["before_edit_look"] += cost if only_look else 0
        edited = edited or any(name in ("Edit", "Write", "NotebookEdit", "MultiEdit") for name, _ in call["used"])
        run = run + 1 if only_look and len(call["used"]) == 1 else 0
        if run > 1:  # The call before could make this look too.
            total["single_looks"] += 1
            total["single_looks_read"] += call["read"] * hit
        total["cost"] += cost
        total["read"] += call["read"] * hit
        total["write_long"] += call["long"] * LONG * inp
        total["write_short"] += call["short"] * SHORT * inp
        total["uncached"] += call["input"] * inp
        total["output"] += output
        total["calls"] += 1
        total["models"][call["model"]] += cost
        cost_of_session += cost
        for part in PARTS:
            parts[part] += grown.get(part, 0)
        last, kept_out = call, call["out"]
    total["last_reads"].append(sum(parts.values()) * hit)
    total["sessions"].append(cost_of_session)
    total["session_calls"].append(len(calls))
    waits = {"waits": total["waits"][was[3]:], "last_reads": [], "cost": cost_of_session}
    total["each"].append((cost_of_session, total["five"] - was[0], total["five_worst"] - was[1],
                          cost_of_session - sum(total["part"][name] for name in CUT) + was[2],
                          cost_of_session * (1 + keep_warm(waits, 8)[0] / 100)))


def empty():
    return {**dict.fromkeys(("cost", "read", "write_long", "write_short", "uncached", "output", "five", "five_worst", "calls",
                             "compactions", "before_edit", "before_edit_look", "single_looks", "single_looks_read",
                             "fit_tokens", "fit_characters", "big", "first_cost"), 0),
            **{name: collections.Counter() for name in ("part", "by_tool", "lost", "lost_count", "gaps", "out", "models")},
            **{name: [] for name in ("first", "first_read", "sessions", "session_calls", "waits", "last_reads", "each")}}


def percent(value, cost):
    return round(100 * value / cost, 1) if cost else 0


def keep_warm(total, cap):
    """Return the change of the cost if small calls keep the cache during a wait, for `cap` hours at most.
    The first value is for a program that knows which sessions wait. The second one also pays for the end of each session."""
    change = 0
    for gap, _, lost, read in total["waits"]:
        change += min(gap, cap * HOUR) // PING * read
        if gap <= cap * HOUR:
            change += read - lost
    ends = sum(total["last_reads"]) * (cap * HOUR // PING)
    return [percent(change, total["cost"]), percent(change + ends, total["cost"])]


def interval(pairs, rounds=4000):
    """Return the change of the cost in % and its 95 % interval. The sessions are the samples."""
    draw = random.Random(1)
    change = lambda some: percent(sum(b - a for a, b in some), sum(a for a, _ in some))
    values = sorted(change(draw.choices(pairs, k=len(pairs))) for _ in range(rounds))
    return [change(pairs), values[int(rounds * .025)], values[int(rounds * .975) - 1]]


def report(total):
    cost = total["cost"]
    share = lambda counter: {name: percent(value, cost) for name, value in counter.most_common()}
    middle = lambda values: round(statistics.median(values), 2) if values else 0
    tools = sum(total["by_tool"].values())
    return {
        "sessions": len(total["sessions"]), "calls": total["calls"], "cost_usd": round(cost / 1e6, 2),
        "median_session_usd": middle([one / 1e6 for one in total["sessions"]]), "median_calls": middle(total["session_calls"]),
        "compactions": total["compactions"], "models_percent": share(total["models"]),
        "cost_percent": {name: percent(total[name], cost) for name in ("write_long", "write_short", "uncached", "read", "output")},
        "prompt_parts_percent": share(total["part"]), "output_parts_percent": share(total["out"]),
        "first_call_tokens_median": middle(total["first"]), "first_call_read_median": middle(total["first_read"]),
        "first_calls_percent": percent(total["first_cost"], cost),
        "second_write_percent": share(total["lost"]), "second_write_count": dict(total["lost_count"]), "gaps": dict(total["gaps"]),
        "waits_over_1_hour": [{"hours": round(gap / HOUR, 1), "prompt_tokens": round(size), "second_write_usd": round(lost / 1e6, 2)}
                              for gap, size, lost, _ in sorted(total["waits"])][:60],
        "keep_warm_change_percent": {f"{cap} hours": keep_warm(total, cap) for cap in CAPS},
        "big_results_percent_of_characters": percent(total["big"], total["fit_characters"]),
        "five_minute_cache_change_percent": [percent(total["five"] - cost, cost), percent(total["five_worst"] - cost, cost)],
        "change_percent_and_95_interval": {name: interval([(one[0], one[place]) for one in total["each"]]) for place, name in enumerate(
            ("five_minute_cache", "five_minute_cache_first_call_cold", "short_output_hook", "keep_warm_8_hours"), 1)},
        "before_first_edit_percent": percent(total["before_edit"], cost),
        "before_first_edit_only_look_percent": percent(total["before_edit_look"], cost),
        "single_looks_in_a_row": total["single_looks"], "single_looks_read_percent": percent(total["single_looks_read"], cost),
        "tokens_for_each_character_of_results": round(total["fit_tokens"] / total["fit_characters"], 3) if total["fit_characters"] else 0,
        "tool_result_tokens_percent": {name: percent(value, tools) for name, value in total["by_tool"].most_common(10)},
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=float, default=30)
    p.add_argument("--logs", type=Path, default=Path.home() / ".claude" / "projects")
    args = p.parse_args()
    since, seen, totals = time.time() - args.days * 86400, set(), collections.defaultdict(empty)
    paths = [path for path in args.logs.rglob("*.jsonl") if path.stat().st_mtime >= since]
    for path in sorted(paths, key=lambda path: path.stat().st_mtime):
        calls, kind = read(path, seen)
        calls = [call for call in calls if call["at"] >= since]
        if calls:
            study(calls, totals[kind])
    print(json.dumps({"days": args.days, "files": len(paths), **{kind: report(totals[kind]) for kind in sorted(totals)}}, indent=1))


if __name__ == "__main__":
    main()
