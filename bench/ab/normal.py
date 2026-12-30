"""Find where the cost of normal Claude Code sessions goes, and calculate what some changes would save.

Like audit.py, the program reads the local logs only. It calls no model and has no network access. It prints sums and counts,
the names of models, tools and programs, and the group of the repository. It prints no path, prompt, code or command.
Standard library only. The costs are at API prices, so they are not a bill.

Each change is calculated on the recorded calls. It assumes that the agent does the same calls. So it is not an A/B result.

Usage: python bench/ab/normal.py [--days 30] [--logs FOLDER]
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import statistics
import time
from pathlib import Path

import audit

SIZES = (50_000, 100_000, 150_000, 200_000, 300_000, 500_000)
SUMMARY = 8_000  # Tokens of a summary that takes the place of the history.
AGAIN = (0, 20_000, 50_000)  # Tokens that the agent reads again after a summary. The true value is not known.
CAPS = (100_000, 150_000, 200_000, 300_000)
IDLE = (50_000, 100_000, 200_000)
NEXT = 20  # Calls after a summary that the program compares.
GROUPS = (("stride", re.compile(r"stride", re.I)), ("matricis", re.compile(r"matricis", re.I)))


def rates(call):
    inp, out, hit = audit.price(call["model"])
    if "haiku-5-5" in call["model"] and call["read"] + call["long"] + call["short"] + call["input"] > 100_000:
        return inp * 5, out * 5, hit * 5
    return inp, out, hit


def written(call, inp):
    return call["long"] * audit.LONG * inp + call["short"] * audit.SHORT * inp + call["input"] * inp


def cost_of(call):
    inp, out, hit = rates(call)
    return call["read"] * hit + written(call, inp) + call["out"] * out


def size(call):
    return call["read"] + call["long"] + call["short"] + call["input"]


def replay(calls, cap=None, idle=None, again=0, small=None):
    """Return the cost of the same calls if a summary takes the place of the history.
    `small`: the prompt after a summary, if it is known from real summaries. If not: the first prompt, SUMMARY and `again`.
    `cap`: when the prompt becomes larger than this. `idle`: before each wait of more than 1 hour, if the prompt is larger than this."""
    if not calls:
        return 0.0
    start = size(calls[0])
    kept = start if small is None else max(0, small - SUMMARY - again)  # This part can come from the cache.
    small = kept + SUMMARY + again
    total, before, mine, last = 0.0, 0, 0, None  # `before`: the recorded prompt. `mine`: the prompt after the change.
    for call in calls:
        inp, out, hit = rates(call)
        prompt, fresh = size(call), call["long"] + call["short"] + call["input"]
        unit = written(call, inp) / fresh if fresh else 0
        if last is None:
            total += cost_of(call)
            before = mine = prompt
            last = call
            continue
        gap = call["asked"] - last["end"]
        limit = idle if idle and gap > audit.HOUR else cap
        if limit and mine > max(limit, small * 1.2):
            # The summary reads the old prompt from the cache and writes the summary. The next call writes the new history.
            total += mine * hit + SUMMARY * out
            total += (SUMMARY + again) * audit.LONG * inp
            mine = small
            if gap > audit.HOUR:  # The cache of the start is also lost. The recorded second write below counts it.
                total -= (SUMMARY + again) * audit.LONG * inp
        if prompt < .7 * before:  # The recorded session made its own summary.
            scale = min(1.0, mine / before) if before else 1.0
            total += call["read"] * hit * min(1.0, mine / prompt) + written(call, inp) * min(1.0, mine / prompt) + call["out"] * out
            mine = min(mine, prompt)
        else:
            grown = max(0, prompt - before)
            new, lost = min(fresh, grown), max(0, fresh - grown)
            scale = mine / before if before else 1.0
            total += call["read"] * hit * scale + (new + lost * scale) * unit + call["out"] * out
            mine += grown if prompt >= before else (prompt - before) * scale
        before, last = prompt, call
    return total


def rows_of(path):
    with path.open(encoding="utf-8", errors="replace") as file:
        for line in file:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def summaries(path, calls):
    """Return the real summaries of a session: what started them, the prompt before and after, and the growth after them.
    The growth of the same number of calls at other places of the session is the comparison."""
    found = []
    marks = [(audit.seconds(row["timestamp"]), (row.get("compactMetadata") or {}).get("trigger", "?")) for row in rows_of(path)
             if row.get("subtype") == "compact_boundary" and "timestamp" in row]
    places = []
    for at, trigger in marks:
        place = next((number for number, call in enumerate(calls) if call["at"] >= at), None)
        if place:
            places.append((place, at, trigger))
    if not places:
        return found
    sizes = [size(call) for call in calls]
    looking = [bool(call["used"]) and all(look for _, look in call["used"]) for call in calls]
    ends = {place for place, _, _ in places}
    clean = lambda first: not any(first < end <= first + NEXT for end in ends) and first + NEXT < len(calls)
    others = [first for first in range(len(calls)) if clean(first) and all(not end <= first < end + NEXT for end in ends)]
    usual = statistics.median(sizes[first + NEXT] - sizes[first] for first in others) if others else None
    usual_looks = statistics.mean(sum(looking[first:first + NEXT]) for first in others) if others else None
    for place, at, trigger in places:
        known = clean(place) and usual is not None
        found.append({"trigger": trigger, "at": at, "before": sizes[place - 1], "after": sizes[place], "idle": at - calls[place - 1]["end"],
                      "wait": calls[place]["asked"] - calls[place - 1]["end"],
                      "extra": sizes[place + NEXT] - sizes[place] - usual if known else None,
                      "extra_looks": sum(looking[place:place + NEXT]) - usual_looks if known else None})
    return found


def beginning(path):
    """Return the characters that come before the first answer, for each type of row. Tool schemas and the system prompt are not in the log."""
    found = collections.Counter()
    for row in rows_of(path):
        if row.get("type") == "assistant":
            break
        if row.get("type") == "attachment" and isinstance(row.get("attachment"), dict):
            found["attachment: " + str(row["attachment"].get("type"))] += len(json.dumps(row["attachment"], ensure_ascii=False))
        elif isinstance(row.get("message"), dict):
            found["message"] += audit.size_of(row["message"].get("content") or "")
    return found


def facts(path, since=0):
    """Return the program that started the session, its group, the messages of the person, and the parts that the agent read again."""
    origin, group, people, reads, again, pictures, read_size, tools = "?", None, 0, {}, 0, 0, 0, collections.Counter()
    asked = {}
    with path.open(encoding="utf-8", errors="replace") as file:
        for line in file:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            message = row.get("message")
            if not isinstance(message, dict):
                continue
            origin = row.get("entrypoint") or origin
            if group is None and row.get("cwd"):
                group = next((name for name, pattern in GROUPS if pattern.search(row["cwd"])), "other")
            content = message.get("content") or []
            if row.get("type") == "assistant":
                for block in content if isinstance(content, list) else []:
                    if block.get("type") == "tool_use":
                        tools[block["name"].split("__")[1] + " (mcp)" if block["name"].startswith("mcp__") else block["name"]] += 1
                        if block["name"] == "Read":
                            value = block.get("input") or {}
                            asked[block["id"]] = (value.get("file_path"), value.get("offset"), value.get("limit"))
                continue
            results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(content, list) else []
            for block in results:
                inner = block.get("content")
                pictures += sum(one.get("type") == "image" for one in inner if isinstance(one, dict)) if isinstance(inner, list) else 0
                key = asked.get(block.get("tool_use_id"))
                if key:
                    length = audit.size_of(inner)
                    read_size += length
                    again += length if reads.get(key) == length else 0  # The same part, with the same length.
                    reads[key] = length
            text = audit.text_of(content)
            if "timestamp" in row and audit.seconds(row["timestamp"]) < since:
                continue
            if not results and not row.get("isMeta") and not row.get("isSidechain") and text and not text.lstrip().startswith("<"):
                people += 1
    return {"origin": origin, "group": group or "other", "people": people, "read": read_size, "again": again, "pictures": pictures, "tools": tools}


def table(sessions, key):
    total, found = sum(one["cost"] for one in sessions), collections.defaultdict(lambda: [0, 0.0])
    for one in sessions:
        found[key(one)][0] += 1
        found[key(one)][1] += one["cost"]
    return {str(name): {"sessions": count, "percent": audit.percent(cost, total)}
            for name, (count, cost) in sorted(found.items(), key=lambda item: -item[1][1])[:12]}


def bucket(value, steps):
    return next((f"to {step:,}" for step in steps if value <= step), f"over {steps[-1]:,}")


def report(sessions):
    total = sum(one["cost"] for one in sessions)
    ordered = sorted((one["cost"] for one in sessions), reverse=True)
    by_size, by_model, sums = collections.defaultdict(lambda: [0, 0.0]), collections.Counter(), audit.empty()
    tools, starts = collections.Counter(), []
    for one in sessions:
        audit.study(one["calls"], sums)
        tools.update(one["tools"])
        starts.append((one["cost"], size(one["calls"][0])))
        for call in one["calls"]:
            cell = by_size[bucket(size(call), SIZES)]
            cell[0] += 1
            cell[1] += cost_of(call)
            by_model[call["model"]] += cost_of(call)
    change = lambda make: audit.interval([(one["cost"], make(one)) for one in sessions])
    changes = {f"summary at {cap:,} tokens, then {again:,} read again": change(lambda one: replay(one["calls"], cap=cap, again=again))
               for cap in CAPS for again in AGAIN}
    changes |= {f"summary before a wait of 1 hour if over {idle:,}, then {again:,} read again":
                change(lambda one: replay(one["calls"], idle=idle, again=again)) for idle in IDLE for again in AGAIN}
    made = [one for session in sessions for one in session["summaries"]]
    middle = lambda values: round(statistics.median(values)) if values else None
    real = {}
    for trigger in sorted({one["trigger"] for one in made}):
        some = [one for one in made if one["trigger"] == trigger]
        extra = [one["extra"] for one in some if one["extra"] is not None]
        real[trigger] = {"count": len(some), "prompt_before": middle([one["before"] for one in some]), "prompt_after": middle([one["after"] for one in some]),
                         "prompt_after_low_high": [min(one["after"] for one in some), max(one["after"] for one in some)],
                         "extra_growth_in_next_calls": middle(extra), "extra_growth_mean": round(statistics.mean(extra)) if extra else None,
                         "extra_growth_each": sorted(map(round, extra)),
                         "extra_looks_mean": round(statistics.mean(one["extra_looks"] for one in some if one["extra"] is not None), 2) if extra else None,
                         "after_a_wait_of_50_minutes": sum(one["wait"] > 3000 for one in some)}
    after, more = middle([one["after"] for one in made]), max(0, middle([one["extra"] for one in made if one["extra"] is not None]) or 0)
    without = sorted(sessions, key=lambda one: -one["cost"])[2:]
    measured = {}
    if made:
        for name, options in {**{f"window {cap:,}": {"cap": cap} for cap in CAPS}, **{f"idle {idle:,}": {"idle": idle} for idle in IDLE[1:]},
                              "window 200,000 and idle 100,000": {"cap": 200_000, "idle": 100_000}}.items():
            one_change = lambda some: audit.interval([(one["cost"], replay(one["calls"], again=more, small=after + more, **options)) for one in some])
            measured[name] = {"all": one_change(sessions), "without_the_2_largest": one_change(without) if len(without) > 1 else None}
    waits = [{"day": time.strftime("%Y-%m-%d", time.gmtime(call["asked"])), "prompt": size(last), "read_after": call["read"], "origin": one["origin"]}
             for one in sessions for last, call in zip(one["calls"], one["calls"][1:])
             if call["asked"] - last["end"] > audit.HOUR and size(last) > 200_000]
    fresh = [one for one in sessions if one["whole"]]
    start_types = collections.defaultdict(list)
    for one in fresh:
        for name, length in one["beginning"].items():
            start_types[name].append(length)
    largest = [{"usd": round(one["cost"] / 1e6, 2), "calls": len(one["calls"]), "people": one["people"], "group": one["group"],
                "origin": one["origin"], "largest_prompt": max(map(size, one["calls"])), "hours": round((one["calls"][-1]["at"] - one["calls"][0]["at"]) / 3600, 1)}
               for one in sorted(sessions, key=lambda one: -one["cost"])[:12]]
    return {
        "sessions": len(sessions), "cost_usd": round(total / 1e6, 2), "replay_check": audit.percent(sum(replay(one["calls"]) for one in sessions) - total, total),
        "largest_sessions_percent": {f"top {count}": audit.percent(sum(ordered[:count]), total) for count in (5, 10, 20, 40)},
        "largest": largest, "origin": table(sessions, lambda one: one["origin"]), "group": table(sessions, lambda one: one["group"]),
        "calls_in_session": table(sessions, lambda one: bucket(len(one["calls"]), (10, 30, 100, 300, 1000))),
        "messages_of_the_person": table(sessions, lambda one: bucket(one["people"], (1, 3, 10, 30))),
        "usd_for_each_message": round(total / 1e6 / max(1, sum(one["people"] for one in sessions)), 2),
        "size_of_prompt": {name: {"calls": count, "percent": audit.percent(cost, total)} for name, (count, cost) in
                           sorted(by_size.items(), key=lambda item: (item[0].startswith("over"), int(item[0].split()[1].replace(",", ""))))},
        "models_percent": {name: audit.percent(cost, total) for name, cost in by_model.most_common()},
        "median_first_prompt": statistics.median(first for _, first in starts),
        "read_again_percent_of_read_characters": audit.percent(sum(one["again"] for one in sessions), sum(one["read"] for one in sessions)),
        "pictures": sum(one["pictures"] for one in sessions), "tool_calls": dict(tools.most_common(20)),
        "real_summaries": real, "used_for_the_measured_change": {"prompt_after": after, "read_again": more},
        "measured_change": measured, "waits_over_1_hour_with_a_prompt_over_200000": sorted(waits, key=lambda one: one["day"]),
        "first_prompt_of_whole_sessions": {f"{origin}, {group}": {"sessions": len(some), "median": middle(some), "low": min(some), "high": max(some)}
            for origin, group in sorted({(one["origin"], one["group"]) for one in fresh})
            for some in [[size(one["calls"][0]) for one in fresh if (one["origin"], one["group"]) == (origin, group)]]},
        "characters_before_first_answer": {name: {"sessions": len(some), "median": middle(some), "high": max(some)} for name, some in
            sorted(start_types.items(), key=lambda item: -sum(item[1]))[:20]},
        "change_percent_and_95_interval": changes, "audit": audit.report(sums)}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=float, default=30)
    p.add_argument("--logs", type=Path, default=Path.home() / ".claude" / "projects")
    args = p.parse_args()
    since, seen, found, kinds = time.time() - args.days * 86400, set(), [], {}
    paths = [path for path in args.logs.rglob("*.jsonl") if path.stat().st_mtime >= since]
    for path in sorted(paths, key=lambda path: path.stat().st_mtime):
        calls, kind = audit.read(path, seen)
        kinds[path.stem] = kind
        whole = bool(calls) and calls[0]["at"] >= since
        calls = [call for call in calls if call["at"] >= since]
        if calls:
            found.append({"path": path, "kind": kind, "calls": calls, "cost": sum(map(cost_of, calls)), "whole": whole})
    children = collections.defaultdict(lambda: collections.Counter())
    for one in found:
        if one["kind"] == "subagent":
            parent = next((kinds[part] for part in one["path"].parts if part in kinds), "unknown parent")
            children[parent]["files"] += 1
            children[parent]["usd"] += one["cost"] / 1e6
            for call in one["calls"]:
                children[parent][call["model"]] += cost_of(call) / 1e6
    normal = [{**one, **facts(one["path"], since), "summaries": summaries(one["path"], one["calls"]), "beginning": beginning(one["path"])} for one in found if one["kind"] == "normal session"]
    kinds_cost = collections.Counter()
    for one in found:
        kinds_cost[one["kind"]] += one["cost"] / 1e6
    print(json.dumps({"days": args.days, "usd_by_kind": {name: round(cost, 2) for name, cost in kinds_cost.most_common()},
                      "subagents_by_parent": {name: {key: round(value, 2) for key, value in cell.items()} for name, cell in children.items()},
                      "normal": report(normal) if normal else None}, indent=1))


if __name__ == "__main__":
    main()
