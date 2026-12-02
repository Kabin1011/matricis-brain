"""Matricis week 0 tools. Run "python w0.py --help".

The hook path is kept small: it does not import argparse or the other modules.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

if len(sys.argv) > 1 and sys.argv[1] == "hook":
    from matricis_w0 import hook

    sys.exit(hook.run(sys.argv[2:]))

import argparse  # noqa: E402
import datetime as _dt  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(prog="w0", description="Matricis week 0 measurement tools.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("install", help="add the logging hooks to Claude Code and Codex global settings")
    p.add_argument("--only", choices=["claude", "codex"], help="change one tool only")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("uninstall", help="remove the logging hooks")
    p.add_argument("--only", choices=["claude", "codex"])
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("spy", help="record full hook payloads for the spike (contains prompts)")
    p.add_argument("state", choices=["on", "off"])
    p.add_argument("--hours", type=float, default=24.0)

    p = sub.add_parser("phase", help="tag new events with a phase, for example baseline or trial-collab")
    p.add_argument("name")

    p = sub.add_parser("log", help="add one incident that the hooks cannot see")
    p.add_argument("category")
    p.add_argument("minutes")
    p.add_argument("note")
    p.add_argument("--tool", default="claude_code", choices=["claude_code", "codex", "other"])
    p.add_argument("--repo", default="")

    p = sub.add_parser("analyze", help="find candidate incidents and compute the stop-rule verdict")
    p.add_argument("--days", type=int, default=14)

    p = sub.add_parser("baseline", help="token and tool-call baseline from local transcripts")
    p.add_argument("action", nargs="?", default="report", choices=["report", "tag"])
    p.add_argument("args", nargs="*", help="for tag: <session_id> <task>")
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--under", action="append", default=[], help="keep sessions whose cwd is under this path")

    p = sub.add_parser("routing", help="draft routing questions or evaluate the baseline router")
    p.add_argument("action", choices=["draft", "eval"])
    p.add_argument("repos", nargs="+", help="repo paths (for eval: the questions CSV first)")

    sub.add_parser("status", help="show the state of the week 0 tools")

    args = parser.parse_args()
    from matricis_w0.common import data_dir, find_repo_root, now_iso, read_jsonl

    if args.cmd in ("install", "uninstall"):
        from matricis_w0 import install

        targets = [args.only] if args.only else ["claude", "codex"]
        print(install.run(targets, remove=args.cmd == "uninstall", dry_run=args.dry_run))
    elif args.cmd == "spy":
        path = data_dir() / "spy.json"
        if args.state == "on":
            until = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=args.hours)
            path.write_text(json.dumps({"until": until.isoformat()}), encoding="utf-8")
            print(f"Spy on until {until.isoformat()}. Payloads: {data_dir() / 'payloads.jsonl'}")
        else:
            path.unlink(missing_ok=True)
            print("Spy off.")
    elif args.cmd == "phase":
        (data_dir() / "phase.txt").write_text(args.name, encoding="utf-8")
        print(f"Phase set to {args.name}.")
    elif args.cmd == "log":
        from matricis_w0 import analyze

        repo = args.repo or find_repo_root(os.getcwd())
        print(f"Added to {analyze.add_manual(args.category, args.minutes, args.note, repo, args.tool)}")
    elif args.cmd == "analyze":
        from matricis_w0 import analyze

        print(analyze.run(args.days))
    elif args.cmd == "baseline":
        from matricis_w0 import baseline

        if args.action == "tag":
            if len(args.args) != 2:
                parser.error("baseline tag needs <session_id> <task>")
            print(f"Tagged in {baseline.tag(args.args[0], args.args[1])}")
        else:
            print(baseline.run(args.days, args.under))
    elif args.cmd == "routing":
        from matricis_w0 import routing

        if args.action == "draft":
            print(f"Draft: {routing.draft(args.repos)}")
        else:
            print(routing.evaluate(args.repos[0], args.repos[1:]))
    elif args.cmd == "status":
        folder = data_dir()
        events = list(read_jsonl(folder / "events.jsonl"))
        print(f"Data folder: {folder}")
        print(f"Events: {len(events)}; last: {events[-1]['at'] if events else 'none'}")
        print(f"Phase: {(folder / 'phase.txt').read_text(encoding='utf-8') if (folder / 'phase.txt').exists() else 'baseline'}")
        spy = folder / "spy.json"
        print(f"Spy: {spy.read_text(encoding='utf-8') if spy.exists() else 'off'} (now {now_iso()})")
        errors = folder / "hook-errors.log"
        if errors.exists():
            tail = errors.read_text(encoding="utf-8").splitlines()[-5:]
            print("Last hook errors:\n  " + "\n  ".join(tail))
    return 0


if __name__ == "__main__":
    sys.exit(main())
