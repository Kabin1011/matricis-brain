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
  python proto/intake/intake.py connect
  python proto/intake/intake.py service
  python proto/intake/intake.py form <file.html>

The command "plan" starts the session of the task and writes the plan. It changes no code.
The command "build" is your approval of the plan. It changes code in the folder "work" of the data folder only.

The command "service" is the bot for the Matricis app. It asks no question. It reads its options from the file
bot.json in the data folder (see bot.example.json), and it writes its state to the store for the app.
The app writes the orders of the owner to the standard input of this command, one JSON object in each line.
The orders also work without Telegram.
The command "connect" does the first start only: it asks for the token and pairs the phone.

The command "form" writes the web page with the two forms for the requester.
The data goes to %USERPROFILE%\\.matricis\\intake.
The first start of the bot asks for the token from BotFather and shows a code. Send the code to the bot.
The bot then answers this Telegram account only. To start again, delete the file telegram.json.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import queue
import re
import secrets
import sqlite3
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agents  # noqa: E402
import cards  # noqa: E402
import discover  # noqa: E402
import forms  # noqa: E402
import gather  # noqa: E402
import model  # noqa: E402
import pipeline  # noqa: E402
import questions  # noqa: E402
import rpi  # noqa: E402
import talk  # noqa: E402
import telegram  # noqa: E402
from claude_cli import ClaudeError  # noqa: E402
from repo import RepoError  # noqa: E402
from store import Store  # noqa: E402


NOT_READY = 3  # Exit code: the owner must do something first. A new start does not help.
ALIVE_SECONDS = 15


def _agent(name: str) -> str:
    if not agents.known(name):
        raise argparse.ArgumentTypeError("use opus, sonnet, haiku or codex")
    return name


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(description="Turn chat messages into draft tasks.")
    main.add_argument("--data", type=Path, default=Path.home() / ".matricis" / "intake")
    commands = main.add_subparsers(dest="command", required=True)
    for name in ("read", "bot", "edit", "plan", "build"):
        command = commands.add_parser(name)
        command.add_argument("--repo", type=Path, help="Target repository. Without it, the code step does not run.")
        command.add_argument("--ref", default="origin/main")
        command.add_argument("--agent", type=_agent, help="Use this agent for all steps: opus, sonnet, haiku or codex.")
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
    commands.add_parser("service")
    commands.add_parser("connect")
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
    # A bot that runs without Telegram waits for this file, so it must be complete when it appears.
    new = path.with_suffix(".new")
    new.write_text(json.dumps({"token": token, "owner": owner}), encoding="utf-8")
    new.replace(path)
    api.call("sendMessage", chat_id=owner, text=cards.HELP)
    print("Paired. The bot answers this account only.")
    return api, owner


class SettingsError(Exception):
    """The settings file is not usable. The text goes to the owner."""


REPO_NAME = re.compile(r"[A-Za-z0-9_.-]{1,30}")  # It must fit in a button of Telegram.
REPO_KEYS = {"repo": str, "ref": str, "skip": list, "setup": list, "generate": list, "check": list,
             "when": dict, "browser": dict}
SHARED_KEYS = {"model": str, "form_url": str, "agents": dict, "limit_usd": (int, float)}
# "model" and "browser" are from an older version. They have no effect.


def _check_values(values, allowed: dict, place: str) -> None:
    if not isinstance(values, dict):
        raise SettingsError(f"{place} must hold one JSON object.")
    for key, value in values.items():
        if key not in allowed:
            raise SettingsError(f"{place} has an unknown name: {key}")
        texts = value if isinstance(value, list) else [value] if isinstance(value, str) else []
        if not isinstance(value, allowed[key]) or not all(isinstance(text, str) for text in texts):
            kind = {str: "a text", list: "a list of texts", dict: "an object"}.get(allowed[key], "a number")
            raise SettingsError(f"In {place}, {key} must be {kind}.")


def _check_when(name: str, own: dict) -> None:
    for pattern, commands in own.get("when", {}).items():
        if not isinstance(commands, list) or not all(isinstance(command, str) for command in commands):
            raise SettingsError(f"In bot.json, {name}, when, {pattern} must be a list of commands.")


def _check_agents(steps: dict) -> None:
    for step, names in steps.items():
        if step in agents.OLD_STEPS:
            continue
        if step not in agents.STEPS:
            raise SettingsError(f"In bot.json, agents has an unknown step: {step}. The steps are {', '.join(agents.STEPS)}.")
        if not isinstance(names, list) or not names or not all(isinstance(name, str) and agents.known(name) for name in names):
            raise SettingsError(f"In bot.json, agents, {step} must be a list with opus, sonnet, haiku or codex.")
        if step == "task" and not all(name in agents.CLAUDE for name in names):
            raise SettingsError("In bot.json, agents, task must be a list with opus, sonnet or haiku. Codex cannot do it.")


def read_settings(path: Path) -> tuple[list[pipeline.Config], str, dict]:
    """Return the options for each repository, the link to the forms, and the agents of the steps.

    "repos" holds an object for each repository. A file with one repository can have its options at the top.
    """
    try:
        values = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise SettingsError(f"Cannot read bot.json: {error}") from error
    repos = values.pop("repos", None) if isinstance(values, dict) else None
    _check_values(values, SHARED_KEYS if repos is not None else {**SHARED_KEYS, **REPO_KEYS}, "bot.json")
    if repos is None:
        name = re.sub(r"[^A-Za-z0-9_.-]", "-", Path(values.get("repo", "")).name)[:30]
        repos = {name or "repo": {key: value for key, value in values.items() if key in REPO_KEYS}}
    if not isinstance(repos, dict) or not repos:
        raise SettingsError("In bot.json, repos must hold an object for each repository.")
    configs, limit = [], values.get("limit_usd", pipeline.Config.limit_usd)
    if isinstance(limit, bool) or limit <= 0:
        raise SettingsError("In bot.json, limit_usd must be more than 0.")
    for name, own in repos.items():
        if not REPO_NAME.fullmatch(name):
            raise SettingsError(f"In bot.json, use only letters, digits, hyphens and dots in the name of a repository: {name}")
        _check_values(own, REPO_KEYS, f"bot.json, {name}")
        _check_when(name, own)
        folder = own.get("repo", "")
        if not folder or not Path(folder).is_dir():
            raise SettingsError(f"In bot.json, repo is not a folder: {folder or '(empty)'}")
        lists = [tuple(own.get(key, ())) for key in ("skip", "setup", "generate", "check")]
        configs.append(pipeline.Config(Path(folder), own.get("ref", "origin/main"), *lists,
                                       tuple((key, tuple(value)) for key, value in own.get("when", {}).items()),
                                       name, limit))
    _check_agents(values.get("agents", {}))
    return configs, values.get("form_url", ""), values.get("agents", {})


def _beat(folder: Path) -> None:
    """Write the time at intervals, also during a long step. The app then knows that the bot runs."""
    store = Store(folder)
    while True:
        time.sleep(ALIVE_SECONDS)
        try:
            store.set("alive", str(time.time()))
        except sqlite3.OperationalError:
            pass  # The store is busy. The next beat is soon.


def app_orders(folder: Path) -> queue.Queue:
    """Read the orders of the app from the standard input, in a thread.

    A question to Claude goes directly to its own thread, so that the answer also comes during long work.
    This pipe comes from the app process only. A different program on this computer cannot write to it.
    """
    events = queue.Queue()
    lines = os.fdopen(os.dup(0), "rb", buffering=0)
    # The programs that the bot starts must not read the orders. On Windows, they would also wait for this pipe.
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)

    def read() -> None:
        store = Store(folder)
        for line in iter(lines.readline, b""):
            text = line.decode("utf-8", errors="replace")
            if not talk.from_app(store, text):
                gather.order_sent(store, text)
                events.put(("order", text))
        store.close()

    threading.Thread(target=read, daemon=True).start()
    return events


def service(store: Store, folder: Path, events: queue.Queue | None = None) -> int:
    """Run the bot without a window. Return NOT_READY when the owner must do something first."""
    try:
        configs, form_url, steps = read_settings(folder / "bot.json")
    except SettingsError as error:
        store.set("error", str(error))
        print(f"ERROR: {error}", file=sys.stderr)
        return NOT_READY
    ask = agents.Agents(store, steps)
    finder = discover.Finder(store, folder / "bot.json", lambda: read_settings(folder / "bot.json")[0])
    store.set("error", "")
    questions.end_sent(store)  # An order that waited for the last bot is lost, so the owner can send its answers again.
    store.set("alive", str(time.time()))
    threading.Thread(target=_beat, args=(folder,), daemon=True).start()
    paired = (folder / "telegram.json").is_file
    try:
        if not paired():
            # The app can give orders already. The bot uses Telegram as soon as the owner connects it.
            store.set("telegram", "off")
            telegram.Bot(None, store, configs, 0, form_url=form_url, ask=ask, finder=finder).forever(events, until=paired)
        store.set("telegram", "on")
        api, owner = connect(folder)
        telegram.Bot(api, store, configs, owner, form_url=form_url, ask=ask, finder=finder).forever(events)
    except Exception as error:
        # The text of an unknown error can hold task text. The app shows the type only.
        store.set("error", f"The bot stopped: {type(error).__name__}. The file bot.log has the details.")
        raise
    return 0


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
            config = pipeline.Config(args.repo, args.ref, tuple(args.skip),
                                     tuple(getattr(args, "setup", ())), tuple(getattr(args, "generate", ())),
                                     tuple(getattr(args, "check", ())))
            ask = agents.Agents(store, dict.fromkeys(agents.STEPS, (args.agent,)) if args.agent else None)
        if args.command == "read":
            if args.text:
                store.add_item(args.text.read_text(encoding="utf-8-sig"), None)
            for path in args.pictures:
                store.add_item("", path.read_bytes())
            show_batch(store, *pipeline.run(store, config, ask))
        elif args.command == "service":
            return service(store, args.data, app_orders(args.data))
        elif args.command == "connect":
            try:
                connect(args.data)
            finally:
                if sys.stdin and sys.stdin.isatty():
                    # The app opens a new console for this command. Keep the last text on the screen.
                    input("Close this window, or press Enter.")
        elif args.command == "bot":
            api, owner = connect(args.data)
            print("The bot is running. Keep this window open. Press Ctrl+C to stop.", flush=True)
            telegram.Bot(api, store, [config], owner, form_url=args.form_url, ask=ask).forever()
        elif args.command == "plan":
            with ask.work(f"plan:{args.number}"):
                number = rpi.make_plan(store, config, args.number, ask)
            if number is None:
                raise SystemExit("This draft does not exist, is closed, or has an empty field.")
            row = store.plan(number)
            print(rpi.plan_markdown(row), f"PLAN NUMBER: {number}", *[f"STATS: {item}" for item in row["stats"]], sep="\n")
        elif args.command == "build":
            with ask.work(f"build:{args.number}"):
                result = rpi.build(store, config, args.number, ask)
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
                print(model.task_markdown(store.draft(args.number), store.repeats(args.number)))
            elif args.command == "approve":
                path = pipeline.approve(store, args.number)
                if path is None:
                    empty = ", ".join(store.draft(args.number)["draft"].get("missing", []))
                    raise SystemExit(f"These fields are empty: {empty}." if empty else "This draft is closed already.")
                print(path)
            elif args.command == "reject":
                print("Rejected." if store.decide(args.number, "rejected") else "This draft is closed already.")
            elif args.command == "edit":
                number = pipeline.revise(store, config, args.number, args.note, ask)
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
