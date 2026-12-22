"""Command line of the intake prototype. Standard library only.

  python proto/intake/intake.py read [--repo <path>] [--ref origin/main] [--skip <path>]
         [--text <file>] [pictures...]
  python proto/intake/intake.py list [--state draft]
  python proto/intake/intake.py show|approve|reject <number>
  python proto/intake/intake.py edit <number> "<note>"
  python proto/intake/intake.py bot [--repo <path>] [--ref origin/main] [--skip <path>]

The data goes to %USERPROFILE%\\.matricis\\intake. For the bot, put the token in the file telegram-token
in this folder, and your Telegram user id in the file telegram-owner.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import model  # noqa: E402
import pipeline  # noqa: E402
import telegram  # noqa: E402
from claude_cli import ClaudeError  # noqa: E402
from repo import RepoError  # noqa: E402
from store import Store  # noqa: E402


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(description="Turn chat messages into draft tasks.")
    main.add_argument("--data", type=Path, default=Path.home() / ".matricis" / "intake")
    commands = main.add_subparsers(dest="command", required=True)
    for name in ("read", "bot", "edit"):
        command = commands.add_parser(name)
        command.add_argument("--repo", type=Path, help="Target repository. Without it, the code step does not run.")
        command.add_argument("--ref", default="origin/main")
        command.add_argument("--model", default="sonnet")
        command.add_argument("--skip", action="append", default=[], metavar="PATH",
                             help="Folder or file that the code step must not see, for example build output.")
        if name == "read":
            command.add_argument("--text", type=Path, help="UTF-8 file with copied chat text.")
            command.add_argument("pictures", nargs="*", type=Path)
        if name == "edit":
            command.add_argument("number", type=int)
            command.add_argument("note")
    commands.add_parser("list").add_argument("--state", choices=model.STATES)
    for name in ("show", "approve", "reject"):
        commands.add_parser(name).add_argument("number", type=int)
    return main


def secret(folder: Path, name: str) -> str:
    path = folder / name
    if not path.is_file():
        raise SystemExit(f"Put the value in this file: {path}")
    return path.read_text(encoding="utf-8-sig").strip()


def show_batch(store: Store, numbers: list[int], warnings: list[str]) -> None:
    for number in numbers:
        print(model.task_markdown(store.draft(number)))
    for line in warnings:
        print(f"WARNING: {line}")
    if numbers:
        for stats in store.batch(store.draft(numbers[0])["batch"])["stats"]:
            print("STATS:", ", ".join(f"{key}={value}" for key, value in stats.items()))


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")  # The Windows console can use a different code page.
    store = Store(args.data)
    try:
        if args.command in ("read", "bot", "edit"):
            config = pipeline.Config(args.repo, args.ref, args.model, tuple(args.skip))
        if args.command == "read":
            if args.text:
                store.add_item(args.text.read_text(encoding="utf-8-sig"), None)
            for path in args.pictures:
                store.add_item("", path.read_bytes())
            show_batch(store, *pipeline.run(store, config))
        elif args.command == "bot":
            api = telegram.Api(secret(args.data, "telegram-token"))
            telegram.Bot(api, store, config, int(secret(args.data, "telegram-owner"))).forever()
        elif args.command == "list":
            for row in store.drafts(args.state):
                print(f"{row['number']:>4}  {row['state']:<9} {row['draft']['type']:<12} {row['draft']['title']}")
        else:
            if store.draft(args.number) is None:
                raise SystemExit("There is no draft with this number.")
            if args.command == "show":
                print(model.task_markdown(store.draft(args.number)))
            elif args.command == "approve":
                print(pipeline.approve(store, args.number) or "This draft is closed already.")
            elif args.command == "reject":
                print("Rejected." if store.decide(args.number, "rejected") else "This draft is closed already.")
            elif args.command == "edit":
                number = pipeline.revise(store, config, args.number, args.note)
                print(model.task_markdown(store.draft(number)) if number else "This draft is closed already.")
    except (ClaudeError, RepoError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
