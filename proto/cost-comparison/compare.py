"""Do one real task in two ways, on two copies of the repository, and compare the cost. Standard library only.

  python compare.py prepare <repository> <commit> <bot.json> <name in bot.json>   Make the two copies. No model call.
  python compare.py matricis    The new flow of Matricis: intake, short plan, approval, build.
  python compare.py normal      One normal session of Claude Code. Work as usual, then type /exit.
  python compare.py report      Print the cost of both.

The folder of this file has request.txt and pictures/, and the folder src with matricis-brain. Nothing goes to GitHub.
"""
import json, os, subprocess, sys, uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "src" / "proto" / "intake"))
import agents, claude_cli, pipeline, rpi  # noqa: E402
from store import Store  # noqa: E402

# USD for one million tokens: input, output, cache read, cache write for 5 minutes, cache write for 1 hour.
PRICES = {"opus": (4, 20, .2, 5, 8), "sonnet": (2, 10, .1, 2.5, 4), "haiku": (.1, .5, .01, .125, .2)}


def git(folder, *args):
    return subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()


def settings():
    return json.loads((HERE / "settings.json").read_text(encoding="utf-8"))


def text():
    return (HERE / "request.txt").read_text(encoding="utf-8")


def pictures():
    return sorted(path for path in (HERE / "pictures").glob("*") if path.is_file())


def prepare(repo, commit, bot, name):
    own = json.loads(Path(bot).read_text(encoding="utf-8-sig"))["repos"][name]
    full = git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
    for copy in ("matricis-copy", "normal-copy"):
        folder = HERE / copy
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(repo), str(folder)], check=True)
        # The copies have no remote, so a session cannot push.
        git(folder, "checkout", "-q", "-B", "start", full)
        git(folder, "remote", "remove", "origin")
        for key in ("user.name", "user.email"):
            git(folder, "config", key, git(repo, "config", key))
    keep = {key: own.get(key, []) for key in ("skip", "setup", "generate", "check")}
    (HERE / "settings.json").write_text(json.dumps(dict(keep, when=own.get("when", {}), commit=full, session=str(uuid.uuid4()))), encoding="utf-8")
    assert text().strip()
    print("commit", full[:8], "| request", len(text()), "characters |", len(pictures()), "pictures |", {key: len(value) for key, value in keep.items()})


def config():
    own = settings()
    return pipeline.Config(HERE / "matricis-copy", "start", *(tuple(own[key]) for key in ("skip", "setup", "generate", "check")),
                           tuple((key, tuple(value)) for key, value in own["when"].items()), "compare")


def paid(store, draft, work):
    """Do the work. At the limit, ask before the session uses more."""
    while True:
        try:
            return work()
        except agents.NoBudget as error:
            if input(f"The session used {error.spent:.2f} USD and reached its limit. Permit 2.50 USD more? (y/n) ").lower() != "y":
                raise SystemExit("Stopped.")
            rpi.permit_more(store, config(), draft)


def matricis():
    store = Store(HERE / "data")
    ask = agents.Agents(store)
    say = lambda step: print("...", step, flush=True)
    if not store.drafts():
        store.add_item(text(), None)  # A text in the item of a picture is a note of the owner, and not the request.
        for path in pictures():
            store.add_item("", path.read_bytes())
        print("Reads the request...", flush=True)
        pipeline.run(store, config(), ask)
    os.environ["CLAUDE_CODE_EFFORT_LEVEL"] = "high"  # The same effort in both ways, as in the settings of the owner.
    drafts = store.drafts()
    draft = drafts[0]["number"]
    if len(drafts) > 1:
        for item in drafts:
            print(item["number"], item["draft"]["title"])
        draft = int(input("The request gave more than one task. Number of the task: "))
    number = store.db.execute("SELECT max(id) FROM plan WHERE draft=?", (draft,)).fetchone()[0]
    if number is None:
        with ask.work(f"plan:{draft}"):
            number = paid(store, draft, lambda: rpi.make_plan(store, config(), draft, ask, say))
    while True:
        row = store.plan(number)
        print("\n" + rpi.plan_markdown(row))
        blocked = rpi.blocked(row)
        note = input("\nThe plan has a blocking question. Type your answer: " if blocked else
                     "\nPress Enter to approve the plan and start the build, or type an answer or a change: ").strip()
        if note:
            number = paid(store, draft, lambda: rpi.revise_plan(store, config(), number, note, ask, say))
        elif not blocked:
            break
    result = paid(store, draft, lambda: rpi.build(store, config(), number, ask, say))
    print("\nPASSED" if result["passed"] else "\nNOT PASSED", "|", len(result["files"]), "files |", result["folder"])
    report()


def normal():
    own, folder = settings(), HERE / "normal-copy"
    if not (HERE / "ready").exists():
        for command in own["setup"]:
            print("...", command, flush=True)
            subprocess.run(command, shell=True, cwd=folder, check=True)
        (HERE / "ready").write_text("")
    prompt = text().strip() + "\n"
    if pictures():
        prompt += "\nPictures of the request:\n" + "\n".join(map(str, pictures())) + "\n"
    prompt += "\nThese commands must pass:\n" + "\n".join([*own["generate"], *own["check"], *(
        f"{command} (only when {pattern} changes)" for pattern, commands in own["when"].items() for command in commands)]) + "\nCommit the result on this branch. Do not push."
    exists = bool(transcripts(own["session"]))
    session = ["--resume", own["session"]] if exists else ["--session-id", own["session"], prompt]
    subprocess.run([claude_cli.find_claude(), "--model", "opus", *session], cwd=folder, env=dict(os.environ, CLAUDE_CODE_EFFORT_LEVEL="high"))
    failed = [command for command in [*own["generate"], *own["check"]]
              if subprocess.run(command, shell=True, cwd=folder, stdin=subprocess.DEVNULL, env=dict(os.environ, CI="1")).returncode]
    (HERE / "normal-checks.json").write_text(json.dumps(failed))
    report()


def transcripts(session):
    root = Path.home() / ".claude" / "projects"
    return [*root.glob(f"*/{session}.jsonl"), *root.glob(f"*/{session}/**/*.jsonl")]


def cost(session):
    """Return the cost and the tokens of a session with its subagents, from the files of Claude Code."""
    calls = {}
    for path in transcripts(session):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                message = json.loads(line).get("message") or {}
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("usage") and message.get("id"):
                calls[message["id"]] = message  # One answer has more than one line. The last one is complete.
    total, tokens = 0.0, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    for message in calls.values():
        price = next((value for name, value in PRICES.items() if name in message.get("model", "")), None)
        if price is None:
            continue
        use = message["usage"]
        hour = (use.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0)
        write = use.get("cache_creation_input_tokens", 0)
        numbers = (use.get("input_tokens", 0), use.get("output_tokens", 0), use.get("cache_read_input_tokens", 0), write - hour, hour)
        total += sum(count * one for count, one in zip(numbers, price)) / 1e6
        for key, count in zip(tokens, (*numbers[:3], write)):
            tokens[key] += count
    return round(total, 3), dict(tokens, calls=len(calls))


def changed(folder):
    return git(folder, "diff", "--shortstat", settings()["commit"], "HEAD") or "no commit"


def report():
    print("\n=== Cost at API prices ===")
    if (HERE / "data").exists():
        store = Store(HERE / "data")
        intake = sum(item.get("cost_usd") or 0 for row in store.db.execute("SELECT stats FROM batch") for item in json.loads(row[0]))
        for item in store.drafts():
            state = json.loads(store.get(f"session:{item['number']}") or "{}")
            if not state.get("spent"):
                continue
            number = store.db.execute("SELECT max(id) FROM plan WHERE draft=?", (item["number"],)).fetchone()[0]
            plan = store.plan(number) if number else {"stats": []}
            words = sum(one.get("cost_usd") or 0 for one in plan["stats"] if one.get("step") == "english")
            print(f"Matricis: {intake + words + state['spent']:.2f} USD = intake {intake:.2f} + translation {words:.2f} + session {state['spent']:.2f}")
            print("  the same session from its file:", *cost(state["id"]))
            if result := plan.get("result"):
                print("  passed:", result["passed"], "| failed checks:", [one["command"] for one in result["checks"] if not one["passed"]],
                      "|", changed(result["folder"]))
    if (HERE / "settings.json").exists() and transcripts(settings()["session"]):
        total, tokens = cost(settings()["session"])
        print(f"Normal session: {total:.2f} USD", tokens)
        if (HERE / "normal-checks.json").exists():
            print("  failed checks:", json.loads((HERE / "normal-checks.json").read_text()), "|", changed(HERE / "normal-copy"))


if __name__ == "__main__":
    os.environ["PYTHONUTF8"] = "1"
    sys.stdout.reconfigure(encoding="utf-8")
    {"prepare": prepare, "matricis": matricis, "normal": normal, "report": report}[sys.argv[1]](*sys.argv[2:])
