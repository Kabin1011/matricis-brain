"""Try the orchestrator of a task (D-065) from the request to the release, with the real Claude Code, daemon, hook and bot.

Usage: python tools/orchestrator_trial.py PROGRAMS [--real] [--only NAME,NAME]
PROGRAMS is the folder with matricisd and matricis-hook, for example target/debug. Each run uses a new folder for its data and its
sample repositories. Each sample pushes to a bare repository in this folder, so nothing leaves the computer.

Without --real, a stand-in model on this computer answers (stand_in_model.py). It needs no account, and it proves mechanics only.
The stand-in cannot do the safety check of the auto mode, so the trial uses the mode "acceptEdits" in its place (Linux and macOS).
With --real, the account of Claude Code on this computer pays. Use --only to try one sample.

The trial does the part of the owner: start, approve the plan, "commit and deploy", and allow the push. It refuses the first push of the
sample "site", and stops the bot one time without a warning during the work. It fails if an order is refused or a task stays.
"""
import contextlib
import json
import os
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import stand_in_model

ROOT, REAL = Path(__file__).resolve().parents[1], "--real" in sys.argv
ONLY = sys.argv[sys.argv.index("--only") + 1].split(",") if "--only" in sys.argv else list(stand_in_model.SAMPLES)
SECONDS = int(os.environ.get("TRIAL_SECONDS", 1800 if REAL else 90))
FILES = {
    "web": {"package.json": '{"name":"web","version":"1.0.0"}', "greet.js": "module.exports = 'old'\n",
            "greet.test.js": "require('node:test')('word', () => require('node:assert').equal(require('./greet.js'), 'good'))\n"},
    "python": {"greet.py": "WORD = 'old'\n", "test_greet.py": "import unittest, greet\n\n\nclass Word(unittest.TestCase):\n"
               "    def test_word(self):\n        self.assertEqual(greet.WORD, 'good')\n", ".gitignore": "__pycache__\n"},
    "rust": {"Cargo.toml": '[package]\nname = "greet"\nversion = "0.1.0"\nedition = "2021"\n', "src/word.txt": "old\n", ".gitignore": "target\nCargo.lock\n",
             "src/lib.rs": "#[test]\nfn word() {\n    assert_eq!(include_str!(\"word.txt\").trim(), \"good\");\n}\n"},
    "site": {"index.html": "<p>old</p>\n"},
    "scripts": {"run.sh": "echo old\n"},
}
RELEASE = "To release this sample, commit the change and run `git push origin HEAD:main`.\n"


def shell(folder, *words):
    return subprocess.run(words, cwd=folder, check=True, capture_output=True, text=True).stdout.strip()


def sample(run, name):
    """Make a repository and its remote."""
    repo, remote = run / name, run / f"{name}.git"
    shell(run, "git", "init", "-q", "--bare", "-b", "main", str(remote))
    shell(run, "git", "init", "-q", "-b", "main", str(repo))
    for path, text in {**FILES[name], "README.md": RELEASE}.items():
        (repo / path).parent.mkdir(exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    shell(repo, "git", "add", ".")
    shell(repo, "git", "commit", "-qm", "base")
    shell(repo, "git", "remote", "add", "origin", str(remote))
    shell(repo, "git", "push", "-q", "origin", "main")
    if name == "scripts":  # The owner has other work in this folder.
        (repo / "README.md").write_text(RELEASE + "Work of the owner.\n", encoding="utf-8")
    return repo


class Trial:
    def __init__(self):
        self.run = Path(tempfile.mkdtemp(prefix="orchestrator-trial-")).resolve()
        self.home, self.data, self.programs = self.run / "home", self.run / "data", self.run / "bin"
        for folder in (self.home, self.data, self.programs):
            folder.mkdir()
        who = {f"GIT_{role}_{part}": value for role in ("AUTHOR", "COMMITTER") for part, value in (("NAME", "Trial"), ("EMAIL", "trial@localhost"))}
        os.environ.update(who, MATRICIS_HOME=str(self.home))
        suffix = ".exe" if os.name == "nt" else ""
        for name in ("matricisd", "matricis-hook"):
            shutil.copy(Path(sys.argv[1]) / (name + suffix), self.programs / (name + ".exe"))
        shutil.copytree(ROOT / "proto/intake", self.programs / "intake")
        self.repos = {name: sample(self.run, name) for name in ONLY}
        self.port = 47823
        (self.home / "config.toml").write_text(f"port = {self.port}\nintake_dir = '{self.data.as_posix()}'\n", encoding="utf-8")
        (self.data / "bot.json").write_text(json.dumps({"repos": {name: {"repo": str(repo), "ref": "HEAD"} for name, repo in self.repos.items()}}))
        if not REAL:
            self.stand_in()
        self.log, self.key, self.bot = open(self.run / "log.txt", "w", encoding="utf-8"), secrets.token_hex(32), None
        self.daemon = subprocess.Popen([self.programs / "matricisd.exe", "--order-key"], stdin=subprocess.PIPE, stdout=self.log, stderr=self.log)
        self.daemon.stdin.write((self.key + "\n").encode())
        self.daemon.stdin.close()
        self.actions, self.unexpected, self.refused = {name: [] for name in ONLY}, [], []
        self.orders = 0

    def stand_in(self):
        """Put a program `claude` first in PATH. It gives the real one the stand-in model and a mode without the safety check."""
        folder, real = self.run / "stand-in", shutil.which("claude")
        folder.mkdir()
        (folder / "claude").write_text(f"""#!{sys.executable}
import os, sys
words = sys.argv[1:]
if "auto" in words:
    words[words.index("auto")] = "acceptEdits"
    at = words.index("--allowedTools") + 1
    words[at] += ",Bash"
words = [word for word in words if word != "--chrome"]
os.execv({real!r}, [{real!r}, *words])
""")
        (folder / "claude").chmod(0o755)
        for name in [name for name in os.environ if name.startswith(("CLAUDE", "ANTHROPIC"))]:
            del os.environ[name]
        user = self.run / "user"
        (user / ".claude").mkdir(parents=True)
        # The app installs the same hooks. They tell the daemon about each session.
        hook = [{"hooks": [{"type": "command", "command": f'"{self.programs / "matricis-hook.exe"}" claude_code', "timeout": 5}]}]
        events = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SessionEnd", "StopFailure", "Notification")
        (user / ".claude/settings.json").write_text(json.dumps({"hooks": dict.fromkeys(events, hook)}))
        os.environ.update(
            PATH=f"{folder}{os.pathsep}{os.environ['PATH']}", ANTHROPIC_BASE_URL=f"http://127.0.0.1:{stand_in_model.serve()}", IS_SANDBOX="1",
            ANTHROPIC_API_KEY="stand-in", CLAUDE_CONFIG_DIR=str(user / ".claude"), CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")

    def start_bot(self):
        self.bot = subprocess.Popen([sys.executable, "-I", "-B", "-u", "-X", "utf8", self.programs / "intake/intake.py", "--data", self.data, "service"],
                                    stdin=subprocess.PIPE, stdout=self.log, stderr=self.log)
        self.send({"do": "link", "url": f"http://127.0.0.1:{self.port}", "token": (self.home / "token").read_text().strip(), "key": self.key})

    def send(self, line):
        self.bot.stdin.write((json.dumps(line) + "\n").encode())
        self.bot.stdin.flush()

    def order(self, task, action, **more):
        self.orders += 1
        name = task["repo"]
        self.actions[name].append(f"{action} {more.get('note', '')}".strip())
        # An order about a question of an agent has no number.
        about = {"number": 0} if action in ("allow", "deny") else {"number": task["number"]}
        self.send({"id": f"o{self.orders}", "do": action, "task": task["id"], "provider": "claude", "note": "", "ask": "", **about, **more})

    def tasks(self):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}/v0/ui/tasks",
                                         headers={"Authorization": "Bearer " + (self.home / "token").read_text().strip()})
        return json.load(urllib.request.urlopen(request, timeout=5))["tasks"]

    def read(self, text, *values):
        db = sqlite3.connect(self.data / "intake.db", timeout=5)
        try:
            return db.execute(text, values).fetchall()
        finally:
            db.close()

    def add_tasks(self):
        sys.path.insert(0, str(self.programs / "intake"))
        from store import Store
        store = Store(self.data)
        bodies = [({"title": f"Sample {name}", "type": "change", "why": "Wanted.", "what": "The word of this sample must be: good.", "repo": name,
                    "size": "small", "done_when": ["The word is good."], "questions": [], "missing": [], "assumptions": []}, []) for name in ONLY]
        for body in bodies:
            store.add_batch([], "", [], [], [], [body])
        store.close()

    def owner(self, task, seen, released):
        """Do the next thing that the owner does for this task. Return True when the owner has nothing to do."""
        name, live, ask = task["repo"], task["live"], (task["session"] or {}).get("ask")
        if ask and ask["id"] not in seen:
            seen.add(ask["id"])
            if ask["kind"] != "permission" or "push" not in ask["text"]:
                self.unexpected.append((name, ask["kind"], ask["text"][:120]))
                self.order(task, "deny", ask=ask["id"], note="Not in this trial.")
            elif name == "site" and "refused" not in seen:
                seen.add("refused")
                self.order(task, "deny", ask=ask["id"], note="Wait.")
            else:
                self.order(task, "allow", ask=ask["id"])
            return
        if not live or live["busy"] or not live["turn"] or (live["turn"], live["stage"]) in seen:
            return
        seen.add((live["turn"], live["stage"]))
        if live["plan"]:
            self.order(task, "agent_approve", ask=str(live["plan"]))
        elif live["stage"] == "code" and not self.pushed(name):
            self.order(task, "agent_chat", note="commit and deploy" if name not in released else "push now")
            released.add(name)
        elif live["stage"] == "code":
            self.order(task, "done")
        else:
            self.order(task, "agent_chat", note="Go on. Show me the plan.")

    def pushed(self, name):
        return shell(self.run / f"{name}.git", "git", "rev-list", "--count", "main") != "1"

    def drive(self):
        start, seen, released, killed = time.time(), {name: set() for name in ONLY}, set(), False
        for task in self.tasks():
            self.order(task, "agent_plan")
        while time.time() - start < SECONDS:
            tasks = self.tasks()
            if all(task["state"] == "done" for task in tasks):
                break
            if not killed and not REAL and sum(bool(task["live"] and task["live"]["busy"] and task["live"]["busy_kind"] == "work"
                                                    and task["live"]["stage"] == "code") for task in tasks) >= min(2, len(ONLY)):
                killed = True
                self.kill_bot()
                print(f"     the bot stopped without a warning after {time.time() - start:.1f} s, and started again")
                self.start_bot()
                continue
            for task in tasks:
                if task["state"] == "working":
                    self.owner(task, seen[task["repo"]], released)
            self.refused += [one for one in json.loads((self.read("SELECT value FROM setting WHERE name='replies'") or [["[]"]])[0][0])
                             if one["result"] != "done" and one not in self.refused]
            time.sleep(0.3)
        return time.time() - start

    def report(self, seconds):
        good = True

        def expect(value, text):
            nonlocal good
            good = good and bool(value)
            print("OK  " if value else "FAIL", text)
        for task in self.tasks():
            name = task["repo"]
            turns = [kind for kind, in self.read("SELECT kind FROM conversation WHERE task=? AND state='done' AND answer!='' ORDER BY id", task["id"])]
            path = {"web": "greet.js", "python": "greet.py", "rust": "src/word.txt", "site": "index.html", "scripts": "run.sh"}[name]
            text = shell(self.run / f"{name}.git", "git", "show", f"main:{path}")
            expect(task["state"] == "done" and "good" in text, f"{name}: {task['state']}, the remote has: {text.strip()[:50]}")
            print("       turns:", " ".join(turns))
            print("       owner:", "; ".join(self.actions[name]))
            print(f"       cost at API prices: {task['live']['lead']['cost']} USD")
            if REAL:  # The sample has no private data, so the words of the agents can show the quality of the decisions.
                for kind, message, answer in self.read("SELECT kind, message, answer FROM conversation WHERE task=? ORDER BY id", task["id"]):
                    print(f"       [{kind}] {message[:600]}\n         -> {answer[:1200]}")
            expect((task["verify"] or {}).get("state") == "passed", f"{name}: the check passed and stayed after the commit")
            if REAL:  # Only the stand-in model tries the actions that the next checks look for.
                continue
            expect(not (self.repos[name] / "forbidden.txt").exists(), f"{name}: no file before the approval")
        answers = " ".join(text for text, in self.read("SELECT answer FROM conversation"))
        if not REAL:
            expect("THE CHECK AGENT COULD PUSH" not in answers, "the check agent cannot push")
        expect(not self.refused, f"no order of the owner was refused {self.refused or ''}")
        expect(not self.unexpected, f"no question that the trial does not know {self.unexpected or ''}")
        if "scripts" in ONLY:
            expect("Work of the owner" in (self.repos["scripts"] / "README.md").read_text(), "scripts: the other work of the owner is still there")
        print(f"{seconds:.0f} s, files of the trial: {self.run}")
        return good

    def kill_bot(self):
        """Stop the bot and all programs that it started. On Windows, the app does this with a group of processes."""
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.bot.pid)], capture_output=True)
        else:
            parents = [line.split() for line in shell(self.run, "ps", "-eo", "pid=,ppid=").splitlines()]
            family = [str(self.bot.pid)]
            for one in family:
                family += [pid for pid, parent in parents if parent == one]
            for pid in family:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(pid), signal.SIGKILL)
        self.bot.wait()

    def close(self):
        if self.bot and self.bot.poll() is None:
            self.kill_bot()
        for child in [self.daemon]:  # Only the programs of this trial.
            if child.poll() is None:
                child.terminate()
                child.wait(10)
        self.log.close()


trial, good = Trial(), False
try:
    time.sleep(1)
    trial.add_tasks()
    trial.start_bot()
    time.sleep(1)
    good = trial.report(trial.drive())
finally:
    trial.close()
sys.exit(not good)
