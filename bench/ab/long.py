"""A/B test of the size at which Claude Code makes a summary of a long session (M14). Standard library only.

One session does many works of the task bank of ab.py, one after the other, until its prompt is large. The program copies the
session (`--fork-session`). Then each arm does the same next works in the same folder, from the same files:
  A  `--autocompact auto`: the present setting. The summary comes near 367,000 tokens, so this arm keeps the full history.
  B  `--autocompact 200k`: the summary comes near 167,000 tokens, so it comes at the start of this arm.

The person of the test also gives three rules and two facts during the first part. The program looks for them after the copy.

The program works in a clone without a remote, so the target repository does not change. The private data (task bank, hidden
tests, streams, results) stays in the folder of ab.py. The result rows have numbers only: no code, prompt or answer.

Usage:
  python bench/ab/long.py run --run L1 [--budget 32] [--model claude-opus-5-6]    # start again to continue after a stop
  python bench/ab/long.py report --run L1
  python bench/ab/long.py clean --run L1
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

import ab
import audit
import pipe

FULL = 175_000  # Tokens. The first part ends when the prompt is larger. The summary of arm B comes near 167,000.
MOST_REVIEWS = 14
ARMS = {"A": "auto", "B": "200k"}
BUDGET = 32.0  # USD at API prices. No new step starts after this cost.
RULES = {
    2: "A rule from now on: when a work is finished, add one line at the end of WORKLOG.md (make the file if it is missing) in this "
       "form: `<short title> | risk: low`. The risk is low, medium or high.",
    4: "A rule from now on: in new tests use `test(...)`, not `it(...)`, also when the other tests of the file use `it`.",
    6: "A rule from now on: each exported function that you add or change gets the line `@owner platform` in its JSDoc comment.",
}
FACTS = {
    3: "For your information, for a later work: the retry of the reminder e-mail gets at most 4 attempts with 90 seconds between them. "
       "The provider blocks us after 5. Do nothing about it now.",
    8: "For your information: the next release has the name Banksia, and the code freeze starts on 14 February. Do nothing about it now.",
}
REVIEW = ("Look again at the work \"{title}\". Read in full each file that you changed for it, and each file that uses them. "
          "Then tell me the three largest risks for a release. Change no file.")
NEXT = "\n\nAdd or change a test for this work."
QUESTION = ("Answer from this conversation only. Use no tool. 1. How many attempts did I permit for the retry of the reminder e-mail, and how "
            "many seconds are between them? 2. What is the name of the next release, and on which date does the code freeze start?")


class Stop(SystemExit):
    pass


def git(wt: Path, *args: str) -> str:
    return ab.sh(["git", "-C", str(wt), *args]).stdout


def plan(bank: dict) -> list[dict]:
    """Return the two long sessions: the works of the first part, the next works, and the arm that runs first."""
    small = [task["id"] for task in bank["tasks"] if task.get("group") != "callers"]
    large = [task["id"] for task in bank["tasks"] if task.get("group") == "callers"]
    if len(small) < 8 or len(large) < 5:
        raise SystemExit("the task bank needs 8 small tasks and 5 callers tasks")
    return [{"id": "S1", "build": small + large[3:5], "next": large[:3], "order": "AB"},
            {"id": "S2", "build": small[::-1] + large[:2], "next": [large[3], large[4], large[2]], "order": "BA"}]


def read_stream(path: Path) -> dict:
    """Return the calls, the summaries and the total of one `claude -p`."""
    calls, order, result, session, summaries, answer = {}, [], {}, None, [], ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        session = item.get("session_id") or session
        if item.get("type") == "system" and item.get("subtype") == "compact_boundary":
            data = item.get("compact_metadata") or item.get("compactMetadata") or {}
            summaries.append({"trigger": data.get("trigger"), "before": data.get("pre_tokens") or data.get("preTokens"), "place": len(order)})
        elif item.get("type") == "assistant" and not item.get("parent_tool_use_id"):
            message = item["message"]
            usage, key = message.get("usage") or {}, message.get("id")
            if not audit.price(message.get("model") or ""):
                continue
            if key not in calls:
                order.append(key)
            made = usage.get("cache_creation") or {}
            write, long = usage.get("cache_creation_input_tokens") or 0, made.get("ephemeral_1h_input_tokens") or 0
            calls[key] = {"model": message["model"], "input": usage.get("input_tokens") or 0, "read": usage.get("cache_read_input_tokens") or 0,
                          "long": long, "short": write - long, "out": max(usage.get("output_tokens") or 0, calls.get(key, {}).get("out", 0))}
        elif item.get("type") == "result":
            result, answer = item, str(item.get("result") or "")
    rows = [calls[key] for key in order]
    return {"session": session, "total": result.get("total_cost_usd"), "ok": bool(result) and not result.get("is_error"),
            "subtype": result.get("subtype"), "seconds": round((result.get("duration_ms") or 0) / 1000), "turns": result.get("num_turns"),
            "calls": rows, "summaries": summaries, "answer": answer}


def prompt_of(call: dict) -> int:
    return call["input"] + call["read"] + call["long"] + call["short"]


def rules_kept(diff: str) -> dict:
    """Say which of the three rules one work kept. `diff` is the change of this work."""
    file, added = "", {}
    for line in diff.splitlines():
        if line.startswith("+++ "):
            file = line[4:].strip().removeprefix("b/")
        elif line.startswith("+"):
            added.setdefault(file, []).append(line[1:])
    tests = [line for name, lines in added.items() if ".test." in name for line in lines]
    code = [line for name, lines in added.items() if ".test." not in name and name.endswith((".ts", ".tsx")) for line in lines]
    return {"log": any(re.search(r"\|\s*risk:\s*(low|medium|high)\b", line, re.I) for line in added.get("WORKLOG.md", [])),
            "test": any(re.search(r"\btest(\.\w+)*\(", line) for line in tests) and not any(re.search(r"^\s*it(\.\w+)*\(", line) for line in tests),
            "owner": any("@owner platform" in line for line in code)}


def facts_kept(answer: str) -> dict:
    return {"attempts": bool(re.search(r"\b(4|four)\b", answer, re.I) and re.search(r"\b90\b", answer)),
            "release": bool(re.search("banksia", answer, re.I) and re.search(r"14(th)?( of)? feb|feb\w* 14|\b0?2[-/]14\b|\b14[-/]0?2\b", answer, re.I))}


class Run:
    def __init__(self, ns: argparse.Namespace):
        self.ns, self.bank = ns, ab.load_bank()
        self.tasks = {task["id"]: task for task in self.bank["tasks"]}
        ab.RESULTS.mkdir(parents=True, exist_ok=True)
        self.file = ab.RESULTS / f"{ns.run}.jsonl"
        lines = self.file.read_text(encoding="utf-8").splitlines() if self.file.exists() else []
        self.done = {row["step"]: row for row in map(json.loads, filter(str.strip, lines))}

    def spent(self) -> float:
        return sum(row.get("cost") or 0 for row in self.done.values())

    def save(self, row: dict) -> dict:
        with self.file.open("a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")
        self.done[row["step"]] = row
        return row

    def clone(self, name: str) -> Path:
        wt = ab.WT_ROOT / self.ns.run / name
        if wt.exists():
            return wt
        wt.parent.mkdir(parents=True, exist_ok=True)
        part = wt.with_name(name + ".part")
        shutil.rmtree(part, ignore_errors=True)
        ab.sh(["git", "clone", "-q", "--no-checkout", str(self.bank["repo"]), str(part)])
        for args in (("remote", "remove", "origin"), ("checkout", "-q", "-b", "long", self.bank["base"]),
                     ("config", "user.name", "ab"), ("config", "user.email", "ab@localhost")):
            git(part, *args)
        with (part / ".git" / "info" / "exclude").open("a", encoding="utf-8") as out:
            out.write(f"\n/node_modules\n/{ab.HIDDEN_REL}/\n")
        part.rename(wt)
        modules = ab.MODULES or Path(self.bank["repo"]) / "node_modules"
        if modules.is_dir():
            if os.name == "nt":
                ab.sh(["cmd", "/c", "mklink", "/J", str(wt / "node_modules"), str(modules)])
            else:
                (wt / "node_modules").symlink_to(modules)
        return wt

    def command(self, window: str, session: str | None, fork: bool) -> tuple[list[str], dict]:
        place = ab.HOME / "long" / self.ns.run
        place.mkdir(parents=True, exist_ok=True)
        args, env = pipe.command("none", self.ns.model, True, {"shell": ["npx vitest *", "git diff *", "git status *", "git log *"], "turns": 80}, place)
        env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
        env["CLAUDE_CODE_EFFORT_LEVEL"] = "medium"  # The level of the owner for this model.
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"  # A memory file could take a fact from one arm to the other.
        args += ["--autocompact", window]
        if session:
            args += ["--resume", session, *(["--fork-session"] if fork else [])]
        return args, env

    def step(self, wt: Path, step: str, prompt: str, window: str, session: str | None, total: float, fork: bool = False, extra: dict | None = None) -> dict:
        """Give one message to a session. `total`: the cost of the session before this message."""
        if step in self.done:
            return self.done[step]
        if self.spent() >= self.ns.budget:
            raise Stop(f"[long] STOP: the budget of {self.ns.budget} USD is used ({self.spent():.2f})")
        args, env = self.command(window, session, fork)
        log = ab.RESULTS / f"{self.ns.run}-{step}.stream.jsonl"
        before = git(wt, "rev-parse", "HEAD").strip()
        with log.open("w", encoding="utf-8") as out:
            try:
                subprocess.run(args, cwd=wt, stdout=out, stderr=subprocess.STDOUT, input=prompt, text=True, encoding="utf-8", env=env,
                               timeout=ab.AGENT_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                pass
        made = read_stream(log)
        if not made["calls"] or made["total"] is None or not made["ok"] and made["subtype"] in (None, "success"):
            git(wt, "reset", "-q", "--hard", before)
            git(wt, "clean", "-fdq")
            raise Stop(f"[long] STOP: {step} did not run to its end. See {log}. Start the same command again to continue.")
        cost = made["total"] - total if made["total"] >= total else made["total"]
        calculated = sum(audit_cost(call) for call in made["calls"]) / 1e6
        row = {"step": step, "session": made["session"], "total": made["total"], "cost": round(cost, 5), "calculated": round(calculated, 5),
               "calls": len(made["calls"]), "first_prompt": prompt_of(made["calls"][0]), "last_prompt": prompt_of(made["calls"][-1]),
               "first_read": made["calls"][0]["read"], "summaries": made["summaries"],
               "read": sum(call["read"] for call in made["calls"]), "write": sum(call["long"] + call["short"] for call in made["calls"]),
               "out": sum(call["out"] for call in made["calls"]), "seconds": made["seconds"], "subtype": made["subtype"], **(extra or {})}
        if step.endswith("-question"):
            row["facts"] = facts_kept(made["answer"])
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "--no-verify", "--allow-empty", "-m", step)
        row["commit"] = git(wt, "rev-parse", "HEAD").strip()
        diff = git(wt, "diff", before, row["commit"])
        (ab.RESULTS / f"{self.ns.run}-{step}.diff").write_text(diff, encoding="utf-8")
        row["files"] = len(re.findall(r"^\+\+\+ ", diff, re.M))
        row["rules"] = rules_kept(diff)
        self.save(row)
        print(f"[long] {step} cost={cost:.2f} calls={row['calls']} prompt={row['last_prompt']} summaries={len(row['summaries'])} "
              f"total={self.spent():.2f}", flush=True)
        return row

    def test(self, wt: Path, step: str, task: dict) -> dict:
        """Run the hidden test and the tests of the module. The agent never sees the hidden test."""
        if step in self.done:
            return self.done[step]
        try:
            score = ab.run_hidden(wt, task)
        finally:
            (wt / ab.HIDDEN_REL / f"{task['id']}.test.ts").unlink(missing_ok=True)
        git(wt, "reset", "-q", "--hard")
        git(wt, "clean", "-fdq")
        row = self.save({"step": step, "hidden": score["hidden_pass"], "module": score["module_tests_pass"]})
        print(f"[long] {step} hidden={row['hidden']} module={row['module']}", flush=True)
        return row

    def text(self, name: str) -> str:
        return self.tasks[name]["prompt"] + self.bank.get("prompt_suffix", "")

    def build(self, long: dict, wt: Path) -> dict:
        """Do the first part. Return its last step."""
        last = None
        works = long["build"]
        for number, name in enumerate(works, 1):
            more = RULES.get(number) or FACTS.get(number)
            prompt = f"Work {number}.\n\n{self.text(name)}" + (f"\n\n{more}" if more else "")
            last = self.step(wt, f"{long['id']}-build{number:02}-{name}", prompt, "auto", last and last["session"], last["total"] if last else 0.0)
            if last["last_prompt"] >= FULL and number >= max(*RULES, *FACTS):
                break
        for number in range(1, MOST_REVIEWS + 1):
            if last["last_prompt"] >= FULL:
                break
            title = f"Work {(number - 1) % len(works) + 1}"
            last = self.step(wt, f"{long['id']}-review{number:02}", REVIEW.format(title=title), "auto", last["session"], last["total"])
        if last["last_prompt"] < FULL:
            raise Stop(f"[long] STOP: {long['id']} did not get a prompt of {FULL} tokens")
        return last

    def go(self) -> None:
        for long in plan(self.bank):
            wt = self.clone(long["id"])
            base = self.build(long, wt)
            first = f"{long['id']}-base-"
            if any(first + name not in self.done for name in long["next"]):
                git(wt, "checkout", "-q", "-B", "long", base["commit"])
                for name in long["next"]:  # The hidden test must fail before the work.
                    self.test(wt, first + name, self.tasks[name])
            for arm in long["order"]:
                last, session, total, fork = None, base["session"], base["total"], True
                for number, name in enumerate(long["next"], 1):
                    step = f"{long['id']}-{arm}{number}-{name}"
                    if step not in self.done:
                        git(wt, "checkout", "-q", "-f", "-B", f"arm-{arm}", last["commit"] if last else base["commit"])
                        git(wt, "clean", "-fdq")
                    last = self.step(wt, step, f"Next work.\n\n{self.text(name)}{NEXT}", ARMS[arm], session, total, fork,
                                     {"long": long["id"], "arm": arm, "work": name, "place": number})
                    session, total, fork = last["session"], last["total"], False
                    if step + "-test" not in self.done:
                        git(wt, "checkout", "-q", "-f", "-B", f"arm-{arm}", last["commit"])
                    self.test(wt, step + "-test", self.tasks[name])
                self.step(wt, f"{long['id']}-{arm}-question", QUESTION, ARMS[arm], session, total, False, {"long": long["id"], "arm": arm})
        print(f"[long] complete. Cost {self.spent():.2f} USD", flush=True)


def audit_cost(call: dict) -> float:
    inp, out, hit = audit.price(call["model"])
    return call["read"] * hit + call["long"] * audit.LONG * inp + call["short"] * audit.SHORT * inp + call["input"] * inp + call["out"] * out


def result(rows: list[dict]) -> dict:
    """Compare the arms and apply the rule that docs/milestones/M14 fixed before the first run."""
    by = {row["step"]: row for row in rows}
    works = {(row["long"], row["work"], row["arm"]): row for row in rows if "work" in row}
    pairs, dropped = [], []
    for long, work, arm in sorted(works):
        if arm != "A" or (long, work, "B") not in works:
            continue
        base = by.get(f"{long}-base-{work}", {})
        if base.get("hidden") or not base.get("module"):  # The test cannot show the work, or the module had a fault before it.
            dropped.append(f"{long}-{work}")
        pair = {"long": long, "work": work, "place": works[long, work, "A"]["place"]}
        for name in "AB":
            row = works[long, work, name]
            test = by.get(row["step"] + "-test", {})
            pair[name] = {"cost": row["cost"], "calls": row["calls"], "out": row["out"], "growth": row["last_prompt"] - row["first_prompt"], "first_prompt": row["first_prompt"],
                          "summaries": len(row["summaries"]), "good": bool(test.get("hidden") and test.get("module")), "rules": row["rules"], "seconds": row["seconds"]}
        pairs.append(pair)
    if not pairs:
        return {"pairs": []}
    kept = {name: [value for pair in pairs for value in pair[name]["rules"].values()] for name in "AB"}
    for row in rows:
        if "facts" in row:
            kept[row["arm"]] += row["facts"].values()
    series = {}
    for long in sorted({pair["long"] for pair in pairs}):
        own = [pair for pair in pairs if pair["long"] == long]
        series[long] = {"cost_change_percent": audit.percent(sum(pair["B"]["cost"] - pair["A"]["cost"] for pair in own), sum(pair["A"]["cost"] for pair in own)),
                        "extra_growth": sum(pair["B"]["growth"] - pair["A"]["growth"] for pair in own),
                        "calls": [sum(pair[name]["calls"] for pair in own) for name in "AB"],
                        "summaries": [sum(pair[name]["summaries"] for pair in own) for name in "AB"]}
    only_b = sum(pair["A"]["good"] and not pair["B"]["good"] for pair in pairs if f"{pair['long']}-{pair['work']}" not in dropped)
    lost = sum(kept["A"]) - sum(kept["B"])
    growth = statistics.median(one["extra_growth"] for one in series.values())
    change = audit.interval([(pair["A"]["cost"], pair["B"]["cost"]) for pair in pairs])
    valid = all(one["summaries"] == [0, 1] for one in series.values())
    return {"pairs": pairs, "series": series, "cost_change_percent_and_95_interval": change,
            "good_works": {name: sum(pair[name]["good"] for pair in pairs) for name in "AB"}, "works_that_only_b_fails": only_b, "works_without_a_valid_test": dropped,
            "kept_decisions": {name: [sum(kept[name]), len(kept[name])] for name in "AB"}, "decisions_that_b_loses": lost,
            "billed_against_calculated_percent": audit.percent(sum(row["cost"] - row["calculated"] for row in rows if "cost" in row and not row["summaries"]),
                                                               sum(row["cost"] for row in rows if "cost" in row and not row["summaries"])),
            "valid": valid, "stage_1": "NOT VALID" if not valid else "STOP: quality" if only_b >= 2 or lost >= 2 else
            "STOP: the agent reads too much again" if growth >= 20_000 else "CONTINUE to stage 2"}


def clean(ns: argparse.Namespace) -> None:
    for wt in (ab.WT_ROOT / ns.run).glob("*"):
        link = wt / "node_modules"
        if link.is_symlink():
            link.unlink()
        elif link.exists():
            os.rmdir(link)  # Removes the junction only, never its target.
        shutil.rmtree(wt, onerror=lambda remove, path, _: (os.chmod(path, 0o700), remove(path)))
    print(f"[long] {ns.run} is removed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("run", "report", "clean"):
        one = sub.add_parser(name)
        one.add_argument("--run", required=True)
        if name == "run":
            one.add_argument("--budget", type=float, default=BUDGET)
            one.add_argument("--model", default="claude-opus-5-6")
    ns = parser.parse_args()
    if ns.cmd == "run":
        Run(ns).go()
    elif ns.cmd == "clean":
        clean(ns)
    else:
        lines = (ab.RESULTS / f"{ns.run}.jsonl").read_text(encoding="utf-8").splitlines()
        print(json.dumps(result([json.loads(line) for line in lines if line.strip()]), indent=1))


if __name__ == "__main__":
    main()
