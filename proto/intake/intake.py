"""Command line of the intake prototype. Standard library only.

  python proto/intake/intake.py read [--repo <path>] [--ref origin/main] [--skip <path>]
         [--text <file>] [pictures...]
  python proto/intake/intake.py list [--state draft]
  python proto/intake/intake.py show|approve|reject <number>
  python proto/intake/intake.py edit <number> "<note>"
  python proto/intake/intake.py bot [--repo <path>] [--ref origin/main] [--skip <path>] [--form-url <link>]
         [--setup <command>] [--generate <command>] --check <command>
  python proto/intake/intake.py plan <draft number> --repo <path> [...]
  python proto/intake/intake.py build <plan number> --repo <path> [--setup <command>] [--generate <command>] --check <command>
  python proto/intake/intake.py form <file.html>

The command "plan" does the research and writes the plan. It changes no code.
The command "build" is your approval of the plan. It changes code in the folder "work" of the data folder only.

The command "form" writes the web page with the two forms for the requester.
The data goes to %USERPROFILE%\\.matricis\\intake.
The first start of the bot asks for the token from BotFather and shows a code. Send the code to the bot.
The bot then answers this Telegram account only. To start again, delete the file telegram.json.
"""
from __future__ import annotations

import argparse
import getpass
import json
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cards  # noqa: E402
import forms  # noqa: E402
import model  # noqa: E402
import pipeline  # noqa: E402
import rpi  # noqa: E402
import telegram  # noqa: E402
from claude_cli import ClaudeError  # noqa: E402
from repo import RepoError  # noqa: E402
from store import Store  # noqa: E402


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(description="Turn chat messages into draft tasks.")
    main.add_argument("--data", type=Path, default=Path.home() / ".matricis" / "intake")
    commands = main.add_subparsers(dest="command", required=True)
    for name in ("read", "bot", "edit", "plan", "build"):
        command = commands.add_parser(name)
        command.add_argument("--repo", type=Path, help="Target repository. Without it, the code step does not run.")
        command.add_argument("--ref", default="origin/main")
        command.add_argument("--model", default="sonnet")
        command.add_argument("--skip", action="append", default=[], metavar="PATH",
                             help="Folder or file that the code step must not see, for example build output.")
        if name == "read":
            command.add_argument("--text", type=Path, help="UTF-8 file with copied chat text.")
            command.add_argument("pictures", nargs="*", type=Path)
        if name == "bot":
            command.add_argument("--form-url", default="", help="Link to the page with the two forms.")
        if name in ("bot", "plan", "build"):
            command.add_argument("--setup", action="append", default=[], metavar="COMMAND",
                                 help="Command that prepares the folder of a build, for example \"npm ci\".")
            command.add_argument("--generate", action="append", default=[], metavar="COMMAND",
                                 help="Command that writes generated files. The commit includes these files.")
            command.add_argument("--check", action="append", default=[], metavar="COMMAND",
                                 help="Command that must pass after a build, for example \"npm test\".")
        if name in ("edit", "plan", "build"):
            command.add_argument("number", type=int)
        if name == "edit":
            command.add_argument("note")
    commands.add_parser("form").add_argument("file", type=Path)
    commands.add_parser("list").add_argument("--state", choices=model.STATES)
    for name in ("show", "approve", "reject"):
        commands.add_parser(name).add_argument("number", type=int)
    return main


def connect(folder: Path, read_token=getpass.getpass, make_api=telegram.Api) -> tuple[telegram.Api, int]:
    """Return the connection and the owner. The first time, ask for the token and pair the phone."""
    path = folder / "telegram.json"
    if path.is_file():
        saved = json.loads(path.read_text(encoding="utf-8"))
        return make_api(saved["token"]), saved["owner"]
    token = read_token("Paste the token from BotFather (the screen does not show it), then press Enter: ").strip()
    api = make_api(token)
    name = api.call("getMe")["username"]
    code = f"{secrets.randbelow(10**6):06d}"
    print(f"Open https://t.me/{name} on your phone, press Start, and send this code: {code}", flush=True)
    owner = telegram.pair(api, code)["id"]
    path.write_text(json.dumps({"token": token, "owner": owner}), encoding="utf-8")
    api.call("sendMessage", chat_id=owner, text=cards.HELP)
    print("Paired. The bot answers this account only.")
    return api, owner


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
    if args.command == "form":
        args.file.write_text(forms.page(), encoding="utf-8")
        return 0
    store = Store(args.data)
    try:
        if args.command in ("read", "bot", "edit", "plan", "build"):
            config = pipeline.Config(args.repo, args.ref, args.model, tuple(args.skip),
                                     tuple(getattr(args, "setup", ())), tuple(getattr(args, "generate", ())),
                                     tuple(getattr(args, "check", ())))
        if args.command == "read":
            if args.text:
                store.add_item(args.text.read_text(encoding="utf-8-sig"), None)
            for path in args.pictures:
                store.add_item("", path.read_bytes())
            show_batch(store, *pipeline.run(store, config))
        elif args.command == "bot":
            api, owner = connect(args.data)
            print("The bot is running. Keep this window open. Press Ctrl+C to stop.", flush=True)
            telegram.Bot(api, store, config, owner, form_url=args.form_url).forever()
        elif args.command == "plan":
            number = rpi.make_plan(store, config, args.number)
            if number is None:
                raise SystemExit("This draft does not exist, is closed, or has an empty field.")
            row = store.plan(number)
            print(rpi.plan_markdown(row), f"PLAN NUMBER: {number}", *[f"STATS: {item}" for item in row["stats"]], sep="\n")
        elif args.command == "build":
            result = rpi.build(store, config, args.number)
            if result is None:
                raise SystemExit("This plan does not exist, is closed, or has a blocking question.")
            print(json.dumps(result, ensure_ascii=False, indent=1))
            return 0 if result["passed"] else 1
        elif args.command == "list":
            for row in store.drafts(args.state):
                print(f"{row['number']:>4}  {row['state']:<9} {row['draft']['type']:<12} {row['draft']['title']}")
        else:
            if store.draft(args.number) is None:
                raise SystemExit("There is no draft with this number.")
            if args.command == "show":
                print(model.task_markdown(store.draft(args.number)))
            elif args.command == "approve":
                path = pipeline.approve(store, args.number)
                if path is None:
                    empty = ", ".join(store.draft(args.number)["draft"].get("missing", []))
                    raise SystemExit(f"These fields are empty: {empty}." if empty else "This draft is closed already.")
                print(path)
            elif args.command == "reject":
                print("Rejected." if store.decide(args.number, "rejected") else "This draft is closed already.")
            elif args.command == "edit":
                number = pipeline.revise(store, config, args.number, args.note)
                print(model.task_markdown(store.draft(number)) if number else "This draft is closed already.")
    except (ClaudeError, RepoError, forms.FormError, telegram.TelegramError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
