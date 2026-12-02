"""Find candidate incidents in events.jsonl and compute the stop-rule verdict.

Automatic detection gives candidates only. The owner confirms each candidate
(column "confirmed" = Y or N). Only confirmed incidents count for the stop rule.
"""
from __future__ import annotations

import csv
import datetime as _dt
import hashlib
from collections import defaultdict
from itertools import combinations
from pathlib import Path

from .common import READ_TOOLS, data_dir, norm_path, now_iso, parse_iso, read_jsonl

OVERLAP_WINDOW_MIN = 120
WRONG_LOCATION_MIN_READS = 5
WRONG_LOCATION_MIN_OTHER_UNITS = 3
COUNTED_FOR_STOP_RULE = {"OVERLAP_SAME_FILE", "OVERLAP_SAME_INTENT", "WRONG_LOCATION"}
CATEGORIES = ["FORGOT_RULE", "OVERLAP_SAME_FILE", "OVERLAP_SAME_INTENT", "WRONG_LOCATION", "REEXPLAIN", "OTHER"]
AUTO_FIELDS = ["id", "date", "repo", "tool", "category", "confidence", "evidence", "sessions",
               "confirmed", "minutes_lost", "note"]
USER_FIELDS = ["category", "confirmed", "minutes_lost", "note"]
MANUAL_FIELDS = ["date", "repo", "tool", "category", "minutes_lost", "note"]


def unit_of(repo: str, path: str) -> str:
    """Return the routing unit of a path: its folder, at most 2 levels below the repo root."""
    path = norm_path(path)
    if repo and path.lower().startswith(repo.lower() + "/"):
        rel = path[len(repo) + 1:]
    else:
        rel = path
    parts = rel.split("/")[:-1]
    return "/".join(parts[:2]) or "."


def _id(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


class Session:
    def __init__(self, sid: str):
        self.sid = sid
        self.tool = ""
        self.repo = ""
        self.phase = ""
        self.first = None
        self.last = None
        self.writes: list[tuple[_dt.datetime, str, str]] = []  # (at, path, via)
        self.events: list[dict] = []


def load_sessions(since: _dt.datetime, events_path: Path | None = None) -> dict[str, Session]:
    sessions: dict[str, Session] = {}
    for event in read_jsonl(events_path or data_dir() / "events.jsonl"):
        try:
            at = parse_iso(event["at"])
        except (KeyError, ValueError):
            continue
        if at < since:
            continue
        session = sessions.setdefault(event.get("sid", "?"), Session(event.get("sid", "?")))
        session.tool = session.tool or event.get("tool", "")
        session.repo = session.repo or event.get("repo", "")
        session.phase = session.phase or event.get("phase", "")
        session.first = at if session.first is None else min(session.first, at)
        session.last = at if session.last is None else max(session.last, at)
        event["_at"] = at
        session.events.append(event)
        if event.get("event") == "PostToolUse":
            for path in event.get("paths", []):
                session.writes.append((at, path, event.get("tn", "")))
        for path in event.get("bash_changed", []):
            session.writes.append((at, path, "shell"))
    for session in sessions.values():
        session.events.sort(key=lambda item: item["_at"])
    return sessions


def detect(sessions: dict[str, Session]) -> list[dict]:
    found: dict[str, dict] = {}
    window = _dt.timedelta(minutes=OVERLAP_WINDOW_MIN)

    def add(category, confidence, at, repo, tool, evidence, sids):
        key = _id(category, repo, evidence, *sorted(sids))
        found.setdefault(key, {
            "id": key, "date": at.date().isoformat(), "repo": repo, "tool": tool,
            "category": category, "confidence": confidence, "evidence": evidence,
            "sessions": " ".join(sorted(sids)), "confirmed": "", "minutes_lost": "", "note": "",
        })

    # 1. Same file written by two sessions inside the window.
    by_path: dict[str, list[tuple[_dt.datetime, Session, str]]] = defaultdict(list)
    for session in sessions.values():
        for at, path, via in session.writes:
            by_path[path.lower()].append((at, session, via))
    same_file_pairs = set()
    for path, writes in by_path.items():
        for (at_a, s_a, via_a), (at_b, s_b, via_b) in combinations(writes, 2):
            if s_a.sid == s_b.sid or abs(at_a - at_b) > window:
                continue
            pair = tuple(sorted((s_a.sid, s_b.sid)))
            same_file_pairs.add((pair, path))
            tools = "+".join(sorted({s_a.tool, s_b.tool}))
            confidence = "HIGH" if "shell" not in (via_a, via_b) else "MEDIUM"
            add("OVERLAP_SAME_FILE", confidence, max(at_a, at_b), s_a.repo, tools,
                f"file={path} via={via_a}/{via_b}", pair)

    # 2. Same unit, different files, two sessions inside the window (proxy for same intent).
    by_unit: dict[tuple[str, str], list[tuple[_dt.datetime, Session, str]]] = defaultdict(list)
    for session in sessions.values():
        for at, path, _via in session.writes:
            by_unit[(session.repo.lower(), unit_of(session.repo, path))].append((at, session, path.lower()))
    for (repo, unit), writes in by_unit.items():
        for (at_a, s_a, p_a), (at_b, s_b, p_b) in combinations(writes, 2):
            if s_a.sid == s_b.sid or p_a == p_b or abs(at_a - at_b) > window:
                continue
            pair = tuple(sorted((s_a.sid, s_b.sid)))
            tools = "+".join(sorted({s_a.tool, s_b.tool}))
            add("OVERLAP_SAME_INTENT", "LOW", max(at_a, at_b), s_a.repo, tools, f"unit={unit}", pair)

    # 3. Many reads in other units before the first write of a turn (proxy for wrong location).
    for session in sessions.values():
        reads: list[str] = []
        wrote = False
        for event in session.events:
            name = event.get("event")
            if name == "UserPromptSubmit":
                reads, wrote = [], False
                for flag in event.get("corr", []):
                    add("FORGOT_RULE", "LOW", event["_at"], session.repo, session.tool,
                        f"correction_phrase={flag} (or REEXPLAIN)", (session.sid, event["at"]))
                continue
            if name != "PreToolUse":
                continue
            if event.get("tn") in READ_TOOLS and event.get("rpath"):
                reads.append(event["rpath"])
            elif event.get("paths") and not wrote:
                wrote = True
                target = unit_of(session.repo, event["paths"][0])
                others = {unit_of(session.repo, path) for path in reads} - {target}
                if len(reads) >= WRONG_LOCATION_MIN_READS and len(others) >= WRONG_LOCATION_MIN_OTHER_UNITS:
                    add("WRONG_LOCATION", "LOW", event["_at"], session.repo, session.tool,
                        f"reads={len(reads)} other_units={len(others)} edit_unit={target}",
                        (session.sid, event["at"]))
    return sorted(found.values(), key=lambda row: (row["date"], row["category"]))


def concurrency_exposure(sessions: dict[str, Session]) -> list[tuple[str, str, str]]:
    """Pairs of sessions that were live at the same time in the same repo."""
    pairs = []
    items = [s for s in sessions.values() if s.repo and s.first and s.last]
    for a, b in combinations(items, 2):
        if a.repo.lower() == b.repo.lower() and a.first <= b.last and b.first <= a.last:
            pairs.append((max(a.first, b.first).date().isoformat(), a.repo, f"{a.sid} {b.sid}"))
    return pairs


def merge_auto_csv(path: Path, rows: list[dict]) -> list[dict]:
    """Write candidates. Keep the columns that the owner already edited."""
    existing: dict[str, dict] = {}
    if path.exists():
        with open(path, encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                existing[row.get("id", "")] = row
    merged = []
    seen = set()
    for row in rows:
        old = existing.get(row["id"])
        if old:
            for field in USER_FIELDS:
                if old.get(field):
                    row[field] = old[field]
        merged.append(row)
        seen.add(row["id"])
    merged.extend(row for key, row in existing.items() if key and key not in seen)  # Keep old rows.
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=AUTO_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(merged)
    return merged


def ensure_manual_log(path: Path) -> None:
    if not path.exists():
        with open(path, "w", encoding="utf-8-sig", newline="") as handle:
            csv.writer(handle).writerow(MANUAL_FIELDS)


def read_manual(path: Path) -> list[dict]:
    ensure_manual_log(path)
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return [row for row in csv.DictReader(handle) if row.get("date")]


def add_manual(category: str, minutes: str, note: str, repo: str, tool: str) -> Path:
    if category not in CATEGORIES:
        raise SystemExit(f"Unknown category {category}. Use one of: {', '.join(CATEGORIES)}")
    path = data_dir() / "incident-log.csv"
    ensure_manual_log(path)
    with open(path, "a", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerow([_dt.date.today().isoformat(), repo, tool, category, minutes, note])
    return path


def week_key(date_text: str) -> str:
    year, week, _ = _dt.date.fromisoformat(date_text).isocalendar()
    return f"{year}-W{week:02d}"


def verdict(confirmed_counts: dict[str, int], days_observed: float) -> str:
    if days_observed < 7:
        return f"INSUFFICIENT_DATA ({days_observed:.1f} days observed; the stop rule needs at least 7)"
    weeks = days_observed / 7.0
    total = sum(confirmed_counts.get(category, 0) for category in COUNTED_FOR_STOP_RULE)
    rate = total / weeks
    if rate < 1.0:
        return f"STOP: {rate:.2f} confirmed overlap or wrong-location incidents per week (< 1). Do not build MVP-1."
    return f"CONTINUE: {rate:.2f} confirmed overlap or wrong-location incidents per week (>= 1)."


def run(days: int) -> str:
    folder = data_dir()
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
    sessions = load_sessions(since)
    rows = merge_auto_csv(folder / "incidents-auto.csv", detect(sessions))
    manual = read_manual(folder / "incident-log.csv")
    exposure = concurrency_exposure(sessions)

    firsts = [s.first for s in sessions.values() if s.first]
    lasts = [s.last for s in sessions.values() if s.last]
    days_observed = (max(lasts) - min(firsts)).total_seconds() / 86400 if firsts else 0.0

    confirmed: dict[str, int] = defaultdict(int)
    pending: dict[str, int] = defaultdict(int)
    per_week: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    minutes = 0.0
    for row in rows:
        mark = (row.get("confirmed") or "").strip().upper()
        if mark == "Y":
            confirmed[row["category"]] += 1
            per_week[week_key(row["date"])][row["category"]] += 1
            minutes += float(row.get("minutes_lost") or 0)
        elif mark == "":
            pending[row["category"]] += 1
    for row in manual:
        confirmed[row["category"]] += 1
        per_week[week_key(row["date"])][row["category"]] += 1
        try:
            minutes += float(row.get("minutes_lost") or 0)
        except ValueError:
            pass

    lines = [
        "# Matricis week 0 report",
        "",
        f"Generated: {now_iso()}. Window: last {days} days. Days with data: {days_observed:.1f}.",
        f"Sessions seen by hooks: {len(sessions)} "
        f"(claude_code {sum(1 for s in sessions.values() if s.tool == 'claude_code')}, "
        f"codex {sum(1 for s in sessions.values() if s.tool == 'codex')}).",
        f"Session pairs live at the same time in the same repo: {len(exposure)}.",
        "",
        "## Stop rule",
        "",
        verdict(confirmed, days_observed),
        "",
        "## Incidents by category",
        "",
        "| Category | Confirmed | Candidates not reviewed |",
        "|---|---|---|",
    ]
    for category in CATEGORIES:
        lines.append(f"| {category} | {confirmed.get(category, 0)} | {pending.get(category, 0)} |")
    phase_of = {sid: session.phase for sid, session in sessions.items()}
    by_phase: dict[str, int] = defaultdict(int)
    for row in rows:
        if (row.get("confirmed") or "").strip().upper() == "Y" and row["category"] in COUNTED_FOR_STOP_RULE:
            by_phase[phase_of.get(row["sessions"].split(" ")[0], "unknown")] += 1
    lines += ["", f"Minutes lost (confirmed): {minutes:.0f}", "",
              "Confirmed overlap and wrong-location incidents by phase (hook rows only): "
              + (", ".join(f"{key} {value}" for key, value in sorted(by_phase.items())) or "none"),
              "", "## Confirmed incidents by week", ""]
    for week in sorted(per_week):
        parts = ", ".join(f"{key} {value}" for key, value in sorted(per_week[week].items()))
        lines.append(f"- {week}: {parts}")
    lines += [
        "",
        "## Next action",
        "",
        f"Review the candidates in {folder / 'incidents-auto.csv'}: set confirmed to Y or N,",
        "and set minutes_lost. Add incidents that the hooks cannot see with: python w0.py log <CATEGORY> <minutes> \"<note>\".",
    ]
    report = "\n".join(lines) + "\n"
    (folder / "report.md").write_text(report, encoding="utf-8")
    return report
