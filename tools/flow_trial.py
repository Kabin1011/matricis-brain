"""Try the workflow of a task (D-051) with the real Claude Code, apart from the installed app.

Usage: python tools/flow_trial.py ROOT REPO [--no-code]. Run it on Windows after a change of the hooks, or for a new Claude Code.
ROOT has `src`, a clone of this repository with a build in src/target/release. It also gets the files of the trial.
REPO is a repository that Claude Code trusts. The trial tells the session to change no file. The push of the trial goes
to a remote that does not exist, so it sends nothing.
With `--no-code`, REPO is a new folder in a repository that Claude Code trusts, because it asks about a new repository. The
trial makes a small product in this folder, without a commit. The cause of the problem is not in the code. The trial looks at
the record of the session (D-052), does the open action, and selects "Check again". This uses the separate check with the real model too.
At its end, the trial selects "Done", looks if the window closes, opens the task again, and selects "Done" while a question waits."""
import json, os, secrets, shutil, subprocess, sys, time, urllib.request
from pathlib import Path

NO_CODE = "--no-code" in sys.argv
root, repo, port = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), 47822
if NO_CODE:
    import record_trial
    assert not repo.exists(), repo
    record_trial.product(repo, "outside")
    if (servers := repo.parent / ".mcp.json").is_file():  # Claude Code asks about each server of the repository. Refuse them.
        (repo / ".claude").mkdir()
        names = list(json.loads(servers.read_text(encoding="utf-8"))["mcpServers"])
        (repo / ".claude/settings.json").write_text(json.dumps({"disabledMcpjsonServers": names}), encoding="utf-8")
run = root / f"run-{int(time.time())}"
home, data, binary = run / "home", run / "data", run / "bin"
for folder in (home, data, binary):
    folder.mkdir(parents=True)
suffix = ".exe" if os.name == "nt" else ""
for name in ("matricisd", "matricis-hook"):
    shutil.copy(root / "src/target/release" / (name + suffix), binary / (name + ".exe"))
shutil.copytree(root / "src/proto/intake", binary / "intake")
(home / "config.toml").write_text(f"port = {port}\nintake_dir = '{data.as_posix()}'\n", encoding="utf-8")
(data / "bot.json").write_text(json.dumps({"repos": {"trial": {"repo": str(repo), "ref": "HEAD"}}}), encoding="utf-8")
os.environ["MATRICIS_HOME"] = str(home)  # The hooks of the new window use this daemon, and not the installed one.
sys.path.insert(0, str(binary / "intake"))
import handoff, pipeline, sessions  # noqa: E402
from store import Store  # noqa: E402

assert handoff.HOOK.is_file(), handoff.HOOK
handoff._translate = lambda row, repeats, ask: (row["draft"], [])
hidden = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
log = open(run / "log.txt", "w", encoding="utf-8")
key = secrets.token_hex(32)
daemon = subprocess.Popen([binary / "matricisd.exe", "--order-key"], stdin=subprocess.PIPE, stdout=log, stderr=log, **hidden)
daemon.stdin.write((key + "\n").encode())
daemon.stdin.close()
bot = subprocess.Popen([sys.executable, "-I", "-B", "-u", "-X", "utf8", binary / "intake/intake.py", "--data", data, "service"],
                       stdin=subprocess.PIPE, stdout=log, stderr=log, **hidden)
window, real_popen = [], subprocess.Popen


def popen(*args, **more):
    child = real_popen(*args, **more)
    window.append(child)
    return child


def page(part="session"):
    request = urllib.request.Request(f"http://127.0.0.1:{port}/v0/ui/tasks",
                                     headers={"Authorization": "Bearer " + (home / "token").read_text().strip()})
    task = json.load(urllib.request.urlopen(request, timeout=5))["tasks"][0]
    return task if part == "task" else task["session"] or {}


def wait(what, check, seconds=120):
    start = time.time()
    while time.time() - start < seconds:
        session = page()
        if check(session):
            print(f"OK   {what}: {time.time() - start:.1f} s", flush=True)
            return session
        time.sleep(0.2)
    raise SystemExit(f"FAIL {what}. Session: {session}")


def send(line):
    bot.stdin.write((json.dumps(line) + "\n").encode())
    bot.stdin.flush()


def order(action, item, note="", answers=None):
    send({"id": "x", "do": action, "number": 0, "task": "T-0001", "note": note, "answers": answers, "ask": item["id"]})


def checked(what, old=0):
    """Wait for the end of the separate check of a new record. Return the task."""
    start = time.time()
    while time.time() - start < 600:
        task = page("task")
        verify = task["verify"] or {}
        if verify.get("work", 0) != old and verify.get("state") in ("passed", "failed", "error"):
            print(f"OK   {what}: {time.time() - start:.1f} s", json.dumps({"note": task["note"], "column": task["column"], **verify}, ensure_ascii=False, indent=1), flush=True)
            return task
        time.sleep(0.5)
    raise SystemExit(f"FAIL {what}: {verify}")


def expect(good, what):
    print("OK  " if good else "FAIL", "", what, flush=True)


def no_code(store):
    """The task has a cause outside the code. The trial does the work of the owner after the first record."""
    item("report", "plan, approval, report", 900)
    task = checked("check of the conclusion")
    verify = task["verify"]
    expect(verify["commits"] == 0 and verify["code"] is False, "no commit, so no push")
    expect(bool(verify["waits"]) and task["note"].startswith("Next: "), "the list of the tasks shows the open action")
    expect(verify["state"] == "passed", "the check agrees with the conclusion")
    (repo / "data/index.json").write_text(json.dumps(record_trial.FULL, indent=1), encoding="utf-8")
    with open(repo / "logs/fill.log", "a", encoding="utf-8") as fill:
        fill.write(time.strftime("%Y-%m-%d %H:%M:%S") + ",100 INFO fill VN: 2 rows\n")
    report = wait("the session is idle", lambda s: s.get("ask") and s["ask"]["kind"] == "report")["ask"]
    seen.add(report["id"])  # After faults of the check, this is a newer report than the first one.
    order("say", report, sessions.AGAIN)
    item("report", "check again, then report", 900)
    task = checked("check of the new conclusion", verify["work"])
    expect(task["verify"]["commits"] == 0, "still no commit")


def closes(what):
    """Select "Done". Look if the window closes by itself."""
    child, start = window[-1], time.time()
    send({"id": "x", "do": "done", "number": 1, "task": "T-0001"})
    while child.poll() is None and time.time() - start < 40:
        time.sleep(0.1)
    expect(child.poll() == 0, f"{what}: the window closes after {time.time() - start:.1f} s, code {child.poll()}")


def open_window(store):
    subprocess.Popen = popen
    try:
        assert handoff.open_task(store, pipeline.Config(repo, "HEAD", name="trial"), 1, None)
    finally:
        subprocess.Popen = real_popen
    window[-1].returncode = None  # `_start` marks the program as ended, but this trial looks at it.


def done_and_again(store):
    session = store.draft(1)["draft"]["session"]
    closes("Done, the session is idle")
    open_window(store)
    row = store.draft(1)
    expect((row["state"], row["draft"]["session"]) == ("working", session), "the same session is open again")
    time.sleep(10)
    expect(window[-1].poll() is None, "the window of an open task stays")
    order("say", item("report", "open again"), "Call AskUserQuestion with one question: Which fruit? Options: Lime, Fig. Then end the turn.")
    item("question", "message after open again")
    closes("Done, a question waits")


def item(kind, what, seconds=180):
    """Wait for the next item. Each permission before it is refused, because the trial needs no other command."""
    while True:
        found = wait(what, lambda s: s.get("ask") and s["ask"]["id"] not in seen, seconds)["ask"]
        seen.add(found["id"])
        print("     ", found["kind"], json.dumps(found["questions"] or found["text"][:600], ensure_ascii=False), flush=True)
        if found["kind"] == kind:
            return found
        if found["kind"] == "permission":
            order("deny", found, "Do not use this tool in the trial. Continue without it.")
        elif found["kind"] == "plan":
            order("allow", found)
        elif found["kind"] == "question":
            order("reply", found, answers={str(index): "You decide" for index in range(len(found["questions"]))})
        else:
            raise SystemExit(f"FAIL {what}: the turn ended")


seen = set()
try:
    time.sleep(3)
    store = Store(data)
    send({"do": "link", "url": f"http://127.0.0.1:{port}", "token": (home / "token").read_text().strip(), "key": key})
    task = {"title": "Trial of the workflow", "type": "question", "why": "Not stated.", "done_when": [], "evidence": [], "assumptions": [],
            "questions": [], "repo": "trial", "size": "small",
            "what": "This is a test of the workflow. Read no file of the repository and change no file of it. First call AskUserQuestion "
                    "with one question: Which colour? Options: Red, Blue. Then show a plan of two lines: write the colour in the chat, then "
                    "end the turn. After the approval, do that."}
    if NO_CODE:
        task.update(title="Vietnam card", type="bug", what=record_trial.UNAVAILABLE, done_when=["The card shows the markets of Vietnam."])
    with store.db:
        store.db.execute("INSERT INTO batch VALUES(1,?,'','[]','[]','[]')", (time.time(),))
        store.db.execute("INSERT INTO draft(id,batch,state,body,quotes,changed) VALUES(1,1,'draft',?,'[]',?)", (json.dumps(task), time.time()))
    open_window(store)
    if NO_CODE:
        no_code(store)
        raise SystemExit
    order("reply", item("question", "question"), answers={"0": "Violet, words of the owner", "1": "All"})
    order("deny", item("plan", "answer in the session, then plan"), "Add a third line with the word lilac.")
    plan = item("plan", "change in the session, then new plan")
    print("OK  " if "lilac" in plan["text"] else "FAIL", " the new plan has the change")
    order("allow", plan)
    report = item("report", "approval, then report")
    print("OK  " if "violet" in report["text"].lower() else "LOOK", " the report has the colour")
    push = sessions.PUSH + " For this trial, run exactly this command: git push nowhere-trial HEAD:trial"
    order("say", report, push)
    order("deny", item("permission", "message in the session, then push asks"), "Not now. Say the word mauve and end the turn.")
    report = item("report", "refusal, then report")
    print("OK  " if "mauve" in report["text"].lower() else "LOOK", " the report follows the refusal")
    order("say", report, push)
    ask = item("permission", "second message, then push asks")
    if ask["text"].strip() != "git push nowhere-trial HEAD:trial":  # Allow only the push that can send nothing.
        order("deny", ask, "This is not the command of the trial.")
        raise SystemExit("FAIL the command is different: " + ask["text"])
    order("allow", ask)
    item("report", "push ran, then report")
    done_and_again(store)
finally:
    for child in [*window, bot, daemon]:  # Only the programs of this trial.
        if child.poll() is not None:
            continue
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(child.pid)], capture_output=True)
        else:
            child.kill()
