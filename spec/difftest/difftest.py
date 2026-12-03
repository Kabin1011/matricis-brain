"""Differential test: the Rust coordination engine against the Python reference model.

Generates random event sequences, runs both, and compares each result.
Usage: python spec/difftest/difftest.py [--runs 300] [--seed 1]
Needs: cargo build -p matricis-core --example coord_replay
"""
import argparse
import json
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "spec"))
from reference.coord_model import Coordinator  # noqa: E402

SESSIONS = ["a", "b", "c"]
REPOS = ["r1", "r2"]
PATHS = ["src/a.py", "SRC/A.py", "src/b.py", "src/auth/x.py", "src/auth/y.py", "lib/z.py", "README.md", "docs/x.md"]
TOOLS = ["Edit", "Write", "apply_patch", "Read", "Bash"]
TEXTS = ["Fix the login token refresh", "fix login token refresh bug", "Add CSV export", "Update docs", ""]


def sequence(rng: random.Random) -> list[dict]:
    at = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
    events = []
    repo_of = {}
    for session in SESSIONS:
        repo_of[session] = rng.choice(REPOS)
        events.append({"op": "register", "at": at.isoformat().replace("+00:00", "Z"), "session": session,
                       "tool": rng.choice(["claude_code", "codex"]), "repo_id": repo_of[session], "worktree": "w"})
    if rng.random() < 0.5:
        events.append({"op": "edges", "at": at.isoformat().replace("+00:00", "Z"), "repo_id": "r1", "edges": [["src", "lib"]]})
    for _ in range(rng.randint(3, 25)):
        at += timedelta(minutes=rng.choice([0, 1, 2, 5, 14, 15, 16, 30, 59, 60, 61]))
        stamp = at.isoformat().replace("+00:00", "Z")
        session = rng.choice(SESSIONS)
        op = rng.choices(["pre_tool", "declare_intent", "fs_write", "claim", "release", "end", "tick", "post_tool"],
                         weights=[10, 3, 3, 2, 1, 1, 2, 1])[0]
        paths = rng.sample(PATHS, rng.randint(1, 2))
        if op == "pre_tool" or op == "post_tool":
            events.append({"op": op, "at": stamp, "session": session, "tool_name": rng.choice(TOOLS), "paths": paths})
        elif op == "declare_intent":
            events.append({"op": op, "at": stamp, "session": session, "task_text": rng.choice(TEXTS),
                           "paths": paths, "symbols": rng.sample(["login", "export", "Token"], rng.randint(0, 2))})
        elif op == "fs_write":
            event = {"op": op, "at": stamp, "repo_id": rng.choice(REPOS), "path": paths[0]}
            if rng.random() < 0.6:
                event["session"] = session
            events.append(event)
        elif op == "claim":
            events.append({"op": op, "at": stamp, "session": session, "paths": paths,
                           "ttl_min": rng.choice([1, 60, 120, 600])})
        elif op == "release":
            events.append({"op": op, "at": stamp, "session": session, "paths": rng.choice(["all", paths])})
        elif op == "end":
            events.append({"op": op, "at": stamp, "session": session})
        else:
            events.append({"op": "tick", "at": stamp})
    return events


def python_results(events):
    model = Coordinator()
    return [model.apply(event) for event in events]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=300)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    rng = random.Random(args.seed)
    runs = [sequence(rng) for _ in range(args.runs)]
    exe = ROOT / "target" / "debug" / "examples" / ("coord_replay.exe" if sys.platform == "win32" else "coord_replay")
    stdin = "\n\n".join("\n".join(json.dumps(event) for event in events) for events in runs) + "\n"
    out = subprocess.run([str(exe)], input=stdin, capture_output=True, text=True, check=True).stdout
    rust_runs = [[json.loads(line) for line in block.strip().splitlines()] for block in out.split("RESET")]
    failures = 0
    for index, events in enumerate(runs):
        expected = python_results(events)
        actual = rust_runs[index]
        for step, (event, want, got) in enumerate(zip(events, expected, actual)):
            if want != got:
                failures += 1
                if failures <= 5:
                    print(f"run {index} step {step} op {event['op']}\n  event  {event}\n  python {want}\n  rust   {got}")
                break
    print(f"runs={len(runs)} mismatched_runs={failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
