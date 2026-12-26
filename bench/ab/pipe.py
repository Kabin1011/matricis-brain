"""Compare one session with a pipeline of sessions, with and without LeanCTX. Standard library only.

Flows:
  single  One session does the full task.
  pipe    Four roles, and each role is a new session: plan, build, review, and fix when the review finds a fault. A role
          gets the text of the role before it, and not its context. The pipelines of 1DevTool and the old one of Matricis
          (D-024) work in this way.
Context tools:
  none    The lean profile of ab.py (M9).
  gov     LeanCTX as `lean-ctx init --agent claude` installs it: hooks that change the results of the native tools.
  hyb     LeanCTX with its own tools (`--mode hybrid`). Its session memory goes from one role to the next.

The names of the arms are single, single-gov, pipe, pipe-gov and pipe-hyb.

LeanCTX runs from HOME/lc/lean-ctx.exe with data folders of its own. The settings of the owner do not change, and
LeanCTX is not installed. Its telemetry is off. The private data stays in the folder of ab.py.

Usage:
  python bench/ab/pipe.py run --run P1 --bank small --arms single,pipe [--tasks T01,T11] [--reps 1] [--workers 4] [--budget 30]
  python bench/ab/pipe.py run --run B1 --bank big   --arms single,pipe
  python bench/ab/pipe.py report --run P1
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import ab

ARMS = ("single", "single-gov", "pipe", "pipe-gov", "pipe-hyb")
LC = ab.HOME / "lc"
GIT_LOCK, WRITE_LOCK, TESTS = threading.Lock(), threading.Lock(), threading.Semaphore(2)
STOP = threading.Event()
SPENT = [0.0]
NO_CLOUD = ("SUPABASE_ACCESS_TOKEN", "SUPABASE_PROJECT_REF")

PLAN = """You are the planner. A different agent does the task and does not see what you read. Read the code that decides the
task. Then write the plan as your answer: the cause, each file and function to change with its lines, the steps, the tests
to add, and the risks. Change no file.

# Task
{task}"""
BUILD = """Do the task. A planner read the code before you and wrote the plan below. Correct the plan where the code shows
that it is wrong.

# Task
{task}

# Plan
{plan}"""
REVIEW = """You are the reviewer. A different agent did the task below. Find only faults that make the result wrong: a missed
requirement, a missed place in the code, a change that breaks something. Read the code that you need. Change no file.
Write PASS or FAIL in the first line of your answer. After FAIL, give each fault with its file and line, and the correction.

# Task
{task}

# Plan
{plan}

# Diff
{diff}"""
FIX = """A different agent did the task below in this folder and did not commit it. A reviewer found faults. Correct the faults
that are real.

# Task
{task}

# Faults
{faults}"""
SAVE = "\n\nBefore you end, save the decisions and the places in the code with ctx_session, for the next agent."
LOAD = "\n\nThe agent before you saved its decisions. Get them first with ctx_session(action=\"load\")."
# The text that `lean-ctx init --agent claude --mode hybrid` puts in the CLAUDE.md of the user (3.12.29), without the notes
# about the memory of Claude Code.
HYBRID_RULES = """## LeanCTX (lean-ctx) - Context Gateway for AI agents

Native Grep/Glob are denied by policy. Prefer `ctx_*` MCP tools for project work:
- `ctx_read` for task-relevant exploration (cached structural views)
- `ctx_shell` for shell commands (command-specific output shaping)
- `ctx_search` instead of Grep/rg (compact results)
- `ctx_tree` instead of ls/find (compact directory maps)
- `ctx_glob` instead of Glob (file pattern matching)
- Project edits: `ctx_read` the region (`symbol=`/`lines:N-M`) -> `ctx_patch` replace_unique; `anchored:N-M` for line+hash ops; `op=create` for new files; relative paths.

Native `Read` is reserved for the edit gate (read-before-write); explore with `ctx_read`.

Read modes: anchored (edit), full (verbatim), map (overview), signatures (API), diff (post-edit), lines:N-M (range), auto."""
GOV_RULES = """lean-ctx keeps Read results lossless. Long Bash output may be cut; its `[lean-ctx: ...]` marker names the full copy to Read. A repeat may show `[unchanged ...]` (full result earlier in this conversation)."""
GOV_CONFIG = """permission_inheritance = "on"

[governor]
r1_read = "on"
r1_bash = "on"
r2 = "on"
r3 = "shadow"
r4 = "on"
r5 = "on"
r6 = "on"
"""


def split(arm: str) -> tuple[str, str]:
    flow, _, tool = arm.partition("-")
    return flow, tool or "none"


def claude() -> str:
    """Return the native program. The batch file of npm cuts an argument at a new line."""
    path = Path(ab.which("claude"))
    native = path.parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
    return str(native if path.suffix.lower() in (".cmd", ".bat") and native.is_file() else path)


def hook(kind: str, matcher: str = ".*", timeout: int = 15) -> dict:
    # Claude Code starts hooks with Git Bash on Windows, so the path has forward slashes.
    command = f'"{(LC / "lean-ctx.exe").as_posix()}" hook {kind}'
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": timeout}]}


def lc_hooks(tool: str) -> dict:
    """Return the hooks that `lean-ctx init` writes in this mode (3.12.29)."""
    if tool == "gov":
        return {"PreToolUse": [hook("rewrite-enforce", "Bash|Read|Grep|Glob"), hook("write-guard", "Write|Edit|MultiEdit|NotebookEdit")],
                "PostToolUse": [hook("govern", "Read|Bash|Grep|Edit|Write|MultiEdit|NotebookEdit")],
                "SessionStart": [hook("govern")], "SessionEnd": [hook("observe")], "PreCompact": [hook("govern")], "PostCompact": [hook("govern")]}
    return {"PreToolUse": [hook("rewrite", "Bash"), hook("redirect", "Read|Grep|Glob"), hook("write-guard", "Write|Edit|MultiEdit|NotebookEdit")],
            "PostToolUse": [hook("observe"), hook("read-dedup", "Read|mcp__lean-ctx__ctx_read")],
            "SessionStart": [hook("observe")], "SessionEnd": [hook("observe")], "PreCompact": [hook("observe")],
            "Stop": [hook("observe")], "UserPromptSubmit": [hook("observe")]}


def lc_env(place: Path) -> dict:
    """Give LeanCTX data folders of its own for one run of a task. All roles of the run use the same folders."""
    env = {f"LEAN_CTX_{name}_DIR": str(place / name.lower()) for name in ("DATA", "CONFIG", "STATE", "CACHE")}
    for path in env.values():
        Path(path).mkdir(parents=True, exist_ok=True)
    return {**env, "LEAN_CTX_TELEMETRY": "off", "DO_NOT_TRACK": "1", "LEAN_CTX_NO_COCKPIT": "1", "LEAN_CTX_NO_UPDATE_CHECK": "1"}


def command(tool: str, model: str, write: bool, bank: dict, place: Path) -> tuple[list[str], dict]:
    shell = [f"{name}({pattern})" for name in ("Bash", "PowerShell") for pattern in bank["shell"]] if write else []
    allowed = ["Read", "Grep", "Glob", *(["Edit", "Write"] if write else []), *shell]
    tools = ["Read", "Grep", "Glob", *(["Bash", "Edit", "Write"] if write else [])]
    servers, env, more = {}, dict(os.environ, ENABLE_TOOL_SEARCH="false", MATRICIS_ROUTE_INJECT="0"), []
    for name in NO_CLOUD:
        env.pop(name, None)
    # The hook of Matricis stops a write to a file that a different session changed, also in a different worktree (D-006).
    # The arms change the same files at the same time. With an empty folder the hook finds no daemon and permits all.
    env["MATRICIS_HOME"] = str(LC / "no-matricis")
    (LC / "no-matricis").mkdir(parents=True, exist_ok=True)
    if bank.get("effort"):
        env["CLAUDE_CODE_EFFORT_LEVEL"] = bank["effort"]
    if tool != "none":
        extra = lc_env(place)
        env.update(extra)
        if tool == "gov":
            (place / "config" / "config.toml").write_text(GOV_CONFIG, encoding="utf-8")
        else:
            # The server gets a user folder of its own, so it cannot change the files of the owner.
            servers = {"lean-ctx": {"command": str(LC / "lean-ctx.exe"), "args": ["mcp"], "env": {**extra, "USERPROFILE": str(place), "HOME": str(place)}}}
            tools = [name for name in tools if name not in ("Grep", "Glob")]
            reads = ("ctx_read", "ctx_search", "ctx_tree", "ctx_glob", "ctx_compose", "ctx_callgraph", "ctx_expand", "ctx_session", "ctx_call")
            allowed += [f"mcp__lean-ctx__{name}" for name in (*reads, *(("ctx_patch", "ctx_shell", "shell") if write else ()))]
            allowed += ["Bash(*lean-ctx*)"] if write else []
        settings = place / "settings.json"
        settings.write_text(json.dumps({"hooks": lc_hooks(tool)}), encoding="utf-8")
        more = ["--settings", str(settings), "--append-system-prompt", HYBRID_RULES if tool == "hyb" else GOV_RULES]
    config = place / "mcp.json"
    config.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    args = [claude(), "-p", "--model", model, "--output-format", "stream-json", "--verbose", "--max-turns", str(bank["turns"]),
            "--permission-mode", "acceptEdits" if write else "dontAsk", "--strict-mcp-config", "--mcp-config", str(config),
            "--allowedTools", ",".join(allowed), "--tools", ",".join(tools), "--disable-slash-commands",
            "--exclude-dynamic-system-prompt-sections", *more]
    return args, env


def read_log(path: Path) -> dict:
    """Return the cost, the tokens, the tools and the size of the tool results of one session."""
    names, calls, sizes, result, listed = {}, collections.Counter(), collections.Counter(), {}, []
    usage = collections.Counter()
    hours = minutes = 0
    seen = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        kind = item.get("type")
        content = (item.get("message") or {}).get("content") if kind in ("assistant", "user") else None
        if kind == "system" and item.get("subtype") == "init":
            listed = item.get("tools") or []
        if kind == "assistant" and item["message"].get("id") not in seen:
            seen.add(item["message"].get("id"))
            made = (item["message"].get("usage") or {}).get("cache_creation") or {}
            hours += made.get("ephemeral_1h_input_tokens", 0)
            minutes += made.get("ephemeral_5m_input_tokens", 0)
        for part in content if isinstance(content, list) else []:
            if part.get("type") == "tool_use":
                names[part["id"]] = part["name"]
                calls[part["name"]] += 1
            elif part.get("type") == "tool_result":
                name = names.get(part.get("tool_use_id"), "?")
                sizes[name] += len(json.dumps(part.get("content"), ensure_ascii=False))
                calls["errors"] += bool(part.get("is_error"))
        if kind == "result":
            result = item  # The cost is the total of the session. The tokens are those of one part, after a background command.
            usage.update({key: value for key, value in (item.get("usage") or {}).items() if key.endswith("_tokens") and isinstance(value, int)})
    return {"cost": result.get("total_cost_usd") or 0.0, "text": str(result.get("result") or ""), "ok": bool(result) and not result.get("is_error"),
            "subtype": result.get("subtype"), "api_calls": len(seen), "seconds": round((result.get("duration_ms") or 0) / 1000, 1),
            "output": usage["output_tokens"], "read": usage["cache_read_input_tokens"],
            "write": usage["cache_creation_input_tokens"], "write_1h": hours, "write_5m": minutes,
            "tools": dict(calls), "result_chars": dict(sizes), "lc_tools": sum(name.startswith("mcp__lean-ctx") for name in listed)}


def session(wt: Path, prompt: str, tool: str, model: str, write: bool, bank: dict, place: Path, log: Path) -> dict:
    if STOP.is_set():
        raise RuntimeError("stopped")
    args, env = command(tool, model, write, bank, place)
    with log.open("w", encoding="utf-8") as out:
        try:
            subprocess.run(args, cwd=wt, stdout=out, stderr=subprocess.STDOUT, input=prompt, text=True, encoding="utf-8",
                           env=env, timeout=bank["timeout"])
        except subprocess.TimeoutExpired:
            pass
    row = read_log(log)
    if not row["ok"] and row["subtype"] in (None, "success"):
        STOP.set()  # A usage limit or a login error is not a result.
        raise RuntimeError(f"the session did not run to its end. See {log}")
    if tool == "hyb" and not row["lc_tools"]:
        STOP.set()
        raise RuntimeError(f"the session did not get the tools of LeanCTX. See {log}")
    with WRITE_LOCK:
        SPENT[0] += row["cost"]
    return row


def flow(kind: str, wt: Path, task: str, tool: str, model: str, bank: dict, place: Path, name: str) -> list[dict]:
    """Do the task. Return one row for each session."""
    rows = []

    def step(role: str, prompt: str, write: bool) -> str:
        row = session(wt, prompt, tool, model, write, bank, place, ab.RESULTS / f"{name}-{role}.stream.jsonl")
        text = row.pop("text")
        rows.append({"role": role, **row})
        return text

    if kind == "single":
        step("single", task, True)
        return rows
    save, load = (SAVE, LOAD) if tool == "hyb" else ("", "")
    plan = step("plan", PLAN.format(task=task) + save, False)
    step("build", BUILD.format(task=task, plan=plan) + load, True)
    verdict = step("review", REVIEW.format(task=task, plan=plan, diff=ab.full_diff(wt)[:60000]) + load, False)
    first = next((line for line in verdict.splitlines() if "PASS" in line or "FAIL" in line), "")
    rows[-1]["verdict"] = "fail" if "FAIL" in first else "pass"
    if "FAIL" in first:
        step("fix", FIX.format(task=task, faults=verdict), True)
    return rows


def small_bank() -> dict:
    bank = ab.load_bank()
    return {**bank, "shell": ["npx vitest *"], "turns": 60, "timeout": ab.AGENT_TIMEOUT_S,
            "tasks": [{**task, "prompt": task["prompt"] + bank.get("prompt_suffix", "")} for task in bank["tasks"]]}


def big_bank() -> dict:
    """Return the real task of the cost test of 25 December 2026 (I4). It has no hidden test, so it uses the checks of the repository."""
    repo, root = ab.load_bank()["repo"], ab.HOME.parent / "t0012-compare"
    own = json.loads((root / "settings.json").read_text(encoding="utf-8"))
    ab.MODULES = root / "sonnet-copy" / "node_modules"
    if not ab.MODULES.is_dir():
        raise SystemExit(f"no folder {ab.MODULES}")
    checks = [*own["generate"], *own["check"]]
    pictures = sorted((root / "pictures").glob("*"))
    prompt = ((root / "request.txt").read_text(encoding="utf-8").strip() + "\n\nPictures of the request:\n" + "\n".join(map(str, pictures))
              + "\n\nThese commands must pass:\n" + "\n".join(checks) + "\nDo not commit. Do not change a database, and do not start the product.")
    return {"repo": repo, "base": own["commit"], "checks": checks, "turns": 200, "timeout": 40 * 60,
            "effort": "high", "shell": ["npx vitest *", "npx tsc *", "git diff *", "git status *", "ls *", *checks],
            "tasks": [{"id": "B1", "prompt": prompt}]}


def score(wt: Path, bank: dict, task: dict) -> dict:
    if "checks" not in bank:
        with TESTS:
            result = ab.run_hidden(wt, task)
        return {"good": result["hidden_pass"] and result["module_tests_pass"], "hidden": result["hidden_pass"], "module": result["module_tests_pass"],
                "missed": [name for name in task["expect"] if name not in ab.changed_files(wt)]}
    with TESTS:
        failed = [one for one in bank["checks"] if subprocess.run(one, shell=True, cwd=wt, stdin=subprocess.DEVNULL, capture_output=True,
                                                                  env=dict(os.environ, CI="1")).returncode]
    return {"good": not failed, "failed": failed}


def one(ns: argparse.Namespace, bank: dict, task: dict, arm: str, rep: int, out_file: Path) -> None:
    if STOP.is_set() or SPENT[0] >= ns.budget:
        return
    kind, tool = split(arm)
    name = f"{task['id']}-{arm}-r{rep}"
    repo, place = Path(bank["repo"]), LC / "data" / ns.run / name
    with GIT_LOCK:
        if (ab.WT_ROOT / ns.run / name).exists():
            ab.remove_worktree(repo, ns.run, name)
        wt = ab.make_worktree(repo, bank["base"], ns.run, name)
    shutil.rmtree(place, ignore_errors=True)
    place.mkdir(parents=True)
    started = time.time()
    try:
        rows = flow(kind, wt, task["prompt"], tool, ns.model, bank, place, f"{ns.run}-{name}")
    except RuntimeError as error:
        print(f"[pipe] {name} STOP: {error}", flush=True)
        return
    seconds = round(time.time() - started, 1)
    (ab.RESULTS / f"{ns.run}-{name}.diff").write_text(ab.full_diff(wt), encoding="utf-8")
    row = {"run": ns.run, "task": task["id"], "arm": arm, "rep": rep, "model": ns.model, "cost": round(sum(item["cost"] for item in rows), 4),
           "seconds": seconds, "files": ab.changed_files(wt), "steps": rows, **score(wt, bank, task)}
    with WRITE_LOCK, out_file.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")
    print(f"[pipe] {name} good={row['good']} cost={row['cost']:.3f} s={seconds:.0f} roles={[item['role'] for item in rows]} total={SPENT[0]:.2f}", flush=True)
    if "checks" not in bank:
        with GIT_LOCK:
            ab.remove_worktree(repo, ns.run, name)


def run(ns: argparse.Namespace) -> None:
    bank = {"small": small_bank, "big": big_bank}[ns.bank]()
    ab.RESULTS.mkdir(parents=True, exist_ok=True)
    out_file = ab.RESULTS / f"{ns.run}.jsonl"
    done, wanted = ab.done_runs(out_file), set(ns.tasks.split(",")) if ns.tasks else None
    jobs = []
    for rep in range(1, ns.reps + 1):
        for task in bank["tasks"]:
            if wanted and task["id"] not in wanted:
                continue
            arms = ns.arms.split(",")
            random.Random(f"{task['id']}{rep}").shuffle(arms)  # The time of day then affects all arms.
            jobs += [(task, arm, rep) for arm in arms if (task["id"], arm, rep) not in done]
    print(f"[pipe] {len(jobs)} runs", flush=True)
    with ThreadPoolExecutor(ns.workers) as pool:
        for future in [pool.submit(one, ns, bank, *job, out_file) for job in jobs]:
            future.result()


def report(ns: argparse.Namespace) -> None:
    rows = [json.loads(line) for line in (ab.RESULTS / f"{ns.run}.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    arms = [arm for arm in ARMS if any(row["arm"] == arm for row in rows)]
    by = collections.defaultdict(lambda: collections.defaultdict(list))
    for row in rows:
        by[row["task"]][row["arm"]].append(row)
    full = {task: value for task, value in by.items() if len({len(value[arm]) for arm in arms}) == 1 and value[arms[0]]}
    print(f"{len(rows)} runs, {len(full)} of {len(by)} tasks complete in all arms")
    for arm in arms:
        own = [row for value in full.values() for row in value[arm]]
        steps = [step for row in own for step in row["steps"]]
        total = {key: sum(step[key] for step in steps) for key in ("api_calls", "output", "read", "write", "write_1h")}
        results = sum(sum(step["result_chars"].values()) for step in steps)
        errors = sum(step["tools"].get("errors", 0) for step in steps)
        print(f"{arm:11} runs={len(own)} cost={sum(row['cost'] for row in own):.3f} good={sum(row['good'] for row in own)} "
              f"min={sum(row['seconds'] for row in own) / 60:.0f} {total} result_chars={results} errors={errors} "
              f"fail_verdicts={sum(step.get('verdict') == 'fail' for step in steps)}")
        roles = collections.Counter()
        for step in steps:
            roles[step["role"]] += step["cost"]
        print("            ", {role: round(cost, 3) for role, cost in roles.items()})
    for base, test in (("single", "pipe"), ("single", "single-gov"), ("pipe", "pipe-gov"), ("pipe", "pipe-hyb"), ("single", "pipe-gov"), ("single", "pipe-hyb")):
        if base in arms and test in arms and full:
            pairs = [(ab.mean([row["cost"] for row in value[base]]), ab.mean([row["cost"] for row in value[test]])) for value in full.values()]
            low, high = ab.interval(pairs)
            print(f"{test} against {base}: cost {-100 * ab.saving(pairs):+.1f} % [{-100 * high:+.1f}, {-100 * low:+.1f}], less in {sum(b < a for a, b in pairs)}/{len(pairs)} tasks")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    runs, reports = sub.add_parser("run"), sub.add_parser("report")
    for one_parser in (runs, reports):
        one_parser.add_argument("--run", required=True)
    runs.add_argument("--bank", choices=("small", "big"), default="small")
    runs.add_argument("--arms", default=",".join(ARMS))
    runs.add_argument("--tasks")
    runs.add_argument("--reps", type=int, default=1)
    runs.add_argument("--workers", type=int, default=4)
    runs.add_argument("--budget", type=float, default=30.0, help="Start no new run after this cost in USD at API prices.")
    runs.add_argument("--model", default="sonnet")
    ns = parser.parse_args()
    {"run": run, "report": report}[ns.cmd](ns)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
