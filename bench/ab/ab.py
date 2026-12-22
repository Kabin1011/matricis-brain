"""A/B runner: one coding task, more arms.

Arms: off (route off), on (route on: MCP tool and injection), lean (route off and a lean
agent profile: 6 built-in tools, no skills or slash commands, dynamic prompt sections in
the first user message for cache reuse across worktrees), leancg (lean plus the CodeGraph
MCP server, with an index of the base commit in each worktree). The coordination hooks stay active in all arms.

Each run of a task and an arm gets its own git worktree of the target repo. The agent is
`claude -p` with stream-json output. After the agent stops, a hidden acceptance test is
copied into the worktree and run together with the existing tests of the module.

Private data (task bank, hidden tests, transcripts, results) stays in
%USERPROFILE%\\.matricis\\ab. This file holds no task text. Standard library only.

Usage:
  python bench/ab/ab.py validate [--tasks T01,T02]    # hidden tests must fail on the base commit
  python bench/ab/ab.py run --run R1 [--tasks T01,T02] [--arms off,on] [--model sonnet]
  python bench/ab/ab.py parallel --run P1 [--briefs W1,W2,W3] [--arm on]
  python bench/ab/ab.py report --run R1 [--arms off,on]
  python bench/ab/ab.py run --run C1 --arms lean,leancg --reps 3   # start again to continue after a stop
  python bench/ab/ab.py compare --run C1 --arms lean,leancg        # mean of the repetitions, with a 95% interval
  python bench/ab/ab.py clean --run R1                # remove the worktrees and branches of a run
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("MATRICIS_AB_HOME", Path.home() / ".matricis" / "ab"))
TASKS_FILE = HOME / "tasks" / "tasks.json"
HIDDEN_DIR = HOME / "tasks" / "hidden"
WT_ROOT = HOME / "wt"
RESULTS = HOME / "results"
INDEX_ROOT = HOME / "index"
MODULES: Path | None = None  # tasks.json "modules" sets a node_modules folder for the base commit
HIDDEN_REL = "__ab__"  # tasks.json "hidden_rel" sets the folder in the target repo
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
ROUTE_TOOL = "mcp__matricis__matricis_route"
LEAN_TOOLS = "Bash,Edit,Glob,Grep,Read,Write"
LEAN_FLAGS = ["--tools", LEAN_TOOLS, "--disable-slash-commands", "--exclude-dynamic-system-prompt-sections"]
LEAN_ARMS = {"lean", "leancg"}
CG_ARM = "leancg"
CG_PREFIX = "mcp__codegraph__"
CG_ENV = {"CODEGRAPH_TELEMETRY": "0", "CODEGRAPH_NO_DAEMON": "1", "CODEGRAPH_NO_UPDATE_CHECK": "1"}
CG_DIR = ".codegraph"
CG_DB = "codegraph.db"
AGENT_TIMEOUT_S = 20 * 60
TEST_TIMEOUT_S = 10 * 60


def load_bank() -> dict:
    global HIDDEN_REL, MODULES
    bank = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    HIDDEN_REL = bank.get("hidden_rel", HIDDEN_REL)
    if bank.get("modules"):
        MODULES = Path(bank["modules"])
        if not MODULES.is_dir():
            raise SystemExit(f"no folder {MODULES}")
    return bank


def sh(args: list[str], cwd: Path | None = None, timeout: int = 600, env: dict | None = None,
       check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env=env)
    if check and proc.returncode != 0:
        raise RuntimeError(f"command failed ({proc.returncode}): {args}\n{proc.stderr[-2000:]}")
    return proc


def which(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise SystemExit(f"{name} is not on PATH")
    return path


def make_worktree(repo: Path, base: str, run: str, name: str) -> Path:
    wt = WT_ROOT / run / name
    branch = f"ab/{run}/{name}"
    if wt.exists():
        raise SystemExit(f"worktree exists: {wt}. Use a new --run name or run clean.")
    wt.parent.mkdir(parents=True, exist_ok=True)
    sh(["git", "-C", str(repo), "worktree", "add", "-q", "-b", branch, str(wt), base])
    modules = MODULES or repo / "node_modules"
    if modules.is_dir():
        # A junction gives the worktree the same dependencies without a copy.
        sh(["cmd", "/c", "mklink", "/J", str(wt / "node_modules"), str(modules)])
    return wt


def changed_files(wt: Path) -> list[str]:
    out = sh(["git", "-C", str(wt), "status", "--porcelain=v1", "--untracked-files=all"]).stdout
    files = []
    for line in out.splitlines():
        path = line[3:].strip().strip('"').replace("\\", "/")
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if path.startswith((HIDDEN_REL, "node_modules", CG_DIR + "/")):
            continue
        files.append(path)
    return sorted(files)


def full_diff(wt: Path) -> str:
    """Diff of tracked and new files against the base commit."""
    skip = [f":(exclude){CG_DIR}", ":(exclude)node_modules"]
    sh(["git", "-C", str(wt), "add", "-A", "-N", "--", ".", *skip], check=False)
    return sh(["git", "-C", str(wt), "diff", "--", ".", *skip], check=False).stdout


def restore_index(saved: Path, wt: Path) -> None:
    """Copy a saved index into a worktree of the same commit.

    CodeGraph compares the time of a file with the time in the index, and gives less detail when they
    are different. So each file gets the time that the index has. The content is the same.
    """
    shutil.copytree(saved, wt / CG_DIR)
    db = sqlite3.connect(wt / CG_DIR / CG_DB)
    try:
        times = db.execute("select path, modified_at from files").fetchall()
    finally:
        db.close()
    for rel, ms in times:
        # The floor of the milliseconds must stay the same.
        ns = int(ms) * 1_000_000 + 500_000
        os.utime(wt / rel, ns=(ns, ns))


def index_codegraph(wt: Path, base: str) -> tuple[float, bool]:
    """Give one worktree its CodeGraph index. Return the build seconds, and True for a new build.

    All worktrees have the same commit, so one build is sufficient for each commit and tool version.
    The agent does not pay for this.
    """
    version = sh([which("codegraph"), "--version"], env={**os.environ, **CG_ENV}).stdout.strip()
    saved = INDEX_ROOT / f"{base}-{version}"
    note = saved / "build.json"
    if note.is_file():
        restore_index(saved / CG_DIR, wt)
        return json.loads(note.read_text(encoding="utf-8"))["seconds"], False
    started = time.time()
    sh([which("codegraph"), "init", str(wt)], cwd=wt, timeout=15 * 60, env={**os.environ, **CG_ENV})
    if not (wt / CG_DIR / CG_DB).is_file():
        raise RuntimeError(f"no CodeGraph index in {wt}")
    seconds = round(time.time() - started, 1)
    shutil.rmtree(saved, ignore_errors=True)
    shutil.copytree(wt / CG_DIR, saved / CG_DIR)
    note.write_text(json.dumps({"seconds": seconds}), encoding="utf-8")  # last, so a stop leaves no half index
    return seconds, True


def run_hidden(wt: Path, task: dict) -> dict:
    target = wt / HIDDEN_REL
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy(HIDDEN_DIR / f"{task['id']}.test.ts", target / f"{task['id']}.test.ts")
    npx = which("npx")
    hidden = f"{HIDDEN_REL}/{task['id']}.test.ts"
    started = time.time()
    proc = sh([npx, "vitest", "run", hidden], cwd=wt, timeout=TEST_TIMEOUT_S, check=False)
    hidden_ok = proc.returncode == 0
    proc2 = sh([npx, "vitest", "run", *task["tests"]], cwd=wt, timeout=TEST_TIMEOUT_S, check=False)
    return {"hidden_pass": hidden_ok, "module_tests_pass": proc2.returncode == 0,
            "test_seconds": round(time.time() - started, 1),
            "hidden_tail": proc.stdout[-1500:], "module_tail": proc2.stdout[-1500:]}


def parse_stream(path: Path) -> dict:
    tool_calls = 0
    before_edit = None
    route_calls = 0
    cg_calls = 0
    cg_empty = 0
    cg_ids: set[str] = set()
    cg_result_chars = 0
    cg_listed = False
    edited: set[str] = set()
    names: list[str] = []
    result: dict = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if item.get("type") == "system" and item.get("subtype") == "init":
            cg_listed = any(str(t).startswith(CG_PREFIX) for t in item.get("tools") or [])
        elif item.get("type") == "user":
            content = item.get("message", {}).get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result" and block.get("tool_use_id") in cg_ids:
                    cg_result_chars += len(json.dumps(block.get("content"), ensure_ascii=False))
        elif item.get("type") == "assistant":
            for block in item.get("message", {}).get("content", []) or []:
                if block.get("type") != "tool_use":
                    continue
                name = block.get("name", "")
                names.append(name)
                if name == ROUTE_TOOL:
                    route_calls += 1
                if name.startswith(CG_PREFIX):
                    cg_calls += 1
                    cg_empty += not block.get("input")
                    cg_ids.add(block.get("id", ""))
                if name in EDIT_TOOLS:
                    if before_edit is None:
                        before_edit = tool_calls
                    fp = (block.get("input") or {}).get("file_path") or ""
                    if fp:
                        edited.add(fp.replace("\\", "/"))
                tool_calls += 1
        elif item.get("type") == "result":
            result = item
    usage = result.get("usage") or {}
    tokens = {k: int(usage.get(k) or 0) for k in
              ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
    return {
        "tool_calls": tool_calls,
        "tool_calls_before_first_edit": before_edit if before_edit is not None else tool_calls,
        "edited_any": before_edit is not None,
        "route_calls": route_calls,
        "cg_listed": cg_listed,
        "cg_calls": cg_calls,
        "cg_empty_calls": cg_empty,
        "cg_result_chars": cg_result_chars,
        "tool_names": names,
        "tokens": tokens,
        "tokens_total": sum(tokens.values()),
        "tokens_uncached": tokens["input_tokens"] + tokens["output_tokens"] + tokens["cache_creation_input_tokens"],
        "cost_usd": result.get("total_cost_usd"),
        "num_turns": result.get("num_turns"),
        "duration_ms": result.get("duration_ms"),
        "is_error": result.get("is_error"),
        "subtype": result.get("subtype"),
        "has_result": bool(result),
    }


def mcp_config(arm: str) -> str:
    if arm == "on":
        exe = shutil.which("matricis") or "matricis"
        servers = {"matricis": {"command": exe, "args": ["mcp"]}}
    elif arm == CG_ARM:
        exe = which("codegraph")
        # npm installs a .cmd shim on Windows. A process cannot start it without cmd.
        shim = ["cmd", "/c"] if exe.lower().endswith((".cmd", ".bat")) else []
        command, *rest = [*shim, exe, "serve", "--mcp"]
        servers = {"codegraph": {"command": command, "args": rest, "env": CG_ENV}}
    else:
        servers = {}
    path = HOME / f"mcp-{arm}.json"
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    return str(path)


def agent_command(arm: str, model: str) -> tuple[list[str], dict]:
    allowed = ["Read", "Grep", "Glob", "Edit", "Write", "MultiEdit",
               "Bash(npx vitest *)", "PowerShell(npx vitest *)"]
    if arm == "on":
        allowed.append(ROUTE_TOOL)
    if arm == CG_ARM:
        allowed.append(CG_PREFIX + "codegraph_explore")
    # The prompt goes through stdin. A .cmd shim cuts a command line at a newline.
    args = [which("claude"), "-p", "--model", model, "--output-format", "stream-json",
            "--verbose", "--max-turns", "60", "--permission-mode", "acceptEdits",
            "--strict-mcp-config", "--mcp-config", mcp_config(arm),
            "--allowedTools", ",".join(allowed)]
    if arm in LEAN_ARMS:
        args += LEAN_FLAGS
    env = dict(os.environ)
    if arm in LEAN_ARMS:
        # Load MCP tool schemas at the start. In M8 a deferred schema gave calls with empty input.
        env["ENABLE_TOOL_SEARCH"] = "false"
    env["MATRICIS_ROUTE_INJECT"] = "1" if arm == "on" else "0"
    return args, env


def run_agent(wt: Path, prompt: str, arm: str, model: str, log: Path) -> int:
    args, env = agent_command(arm, model)
    with log.open("w", encoding="utf-8") as out:
        try:
            proc = subprocess.run(args, cwd=wt, stdout=out, stderr=subprocess.STDOUT, input=prompt,
                                  text=True, encoding="utf-8", env=env, timeout=AGENT_TIMEOUT_S)
            return proc.returncode
        except subprocess.TimeoutExpired:
            return -9


def in_expected(files: list[str], expect: list[str]) -> bool:
    dirs = {e.rsplit("/", 1)[0] + "/" for e in expect}
    source = [f for f in files if ".test." not in f and "__snapshots__" not in f]
    return bool(source) and all(any(f.startswith(d) for d in dirs) for f in source)


def done_runs(out_file: Path) -> set[tuple]:
    """Runs that are in the result file. A second start of the same command skips them."""
    if not out_file.exists():
        return set()
    rows = [json.loads(l) for l in out_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    return {(r["task"], r["arm"], r.get("rep", 1)) for r in rows if "task" in r}


def remove_worktree(repo: Path, run: str, name: str) -> None:
    """Remove one worktree and its branch. The junction goes first, so its target stays."""
    wt = WT_ROOT / run / name
    if (wt / "node_modules").exists():
        os.rmdir(wt / "node_modules")
    sh(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], check=False)
    sh(["git", "-C", str(repo), "worktree", "prune"], check=False)
    sh(["git", "-C", str(repo), "branch", "-D", f"ab/{run}/{name}"], check=False)
    if wt.exists():
        raise SystemExit(f"cannot remove {wt}")


def cmd_run(ns: argparse.Namespace) -> None:
    bank = load_bank()
    repo = Path(bank["repo"])
    wanted = set(ns.tasks.split(",")) if ns.tasks else None
    arms = ns.arms.split(",")
    RESULTS.mkdir(parents=True, exist_ok=True)
    out_file = RESULTS / f"{ns.run}.jsonl"
    done = done_runs(out_file)
    for rep in range(1, ns.reps + 1):
        for task in bank["tasks"]:
            if wanted and task["id"] not in wanted:
                continue
            # Change the arm order between tasks and repetitions. The time of day then affects all arms.
            order = arms if (int(task["id"][1:]) + rep) % 2 else list(reversed(arms))
            for arm in order:
                if (task["id"], arm, rep) in done:
                    continue
                run_one(ns, bank, repo, task, arm, rep, out_file)


def run_one(ns: argparse.Namespace, bank: dict, repo: Path, task: dict, arm: str, rep: int, out_file: Path) -> None:
    name = f"{task['id']}-{arm}" + (f"-r{rep}" if ns.reps > 1 else "")
    print(f"[ab] {ns.run} {name} start", flush=True)
    if (WT_ROOT / ns.run / name).exists():  # an interrupted run
        remove_worktree(repo, ns.run, name)
    wt = make_worktree(repo, bank["base"], ns.run, name)
    index_s, index_fresh = index_codegraph(wt, bank["base"]) if arm == CG_ARM else (0.0, False)
    log = RESULTS / f"{ns.run}-{name}.stream.jsonl"
    started = time.time()
    code = run_agent(wt, task["prompt"] + bank.get("prompt_suffix", ""), arm, ns.model, log)
    metrics = parse_stream(log)
    # A usage limit or a login error is not a result. A timeout and the turn limit are results.
    if code != -9 and (not metrics["has_result"] or metrics["subtype"] == "success" and metrics["is_error"]):
        raise SystemExit(f"[ab] {name} did not run to the end (exit {code}). See {log}. "
                         "Start the same command again to continue.")
    if arm == CG_ARM and not metrics["cg_listed"]:
        raise SystemExit(f"[ab] {name}: the agent did not get the CodeGraph tool. The run is not valid. See {log}.")
    files = changed_files(wt)
    (RESULTS / f"{ns.run}-{name}.diff").write_text(full_diff(wt), encoding="utf-8")
    score = run_hidden(wt, task)
    row = {"run": ns.run, "task": task["id"], "arm": arm, "rep": rep, "model": ns.model, "exit": code,
           "wall_s": round(time.time() - started, 1), "index_s": index_s, "index_fresh": index_fresh,
           "changed_files": files,
           "exact_file": all(e in files for e in task["expect"]),
           "missed_files": [e for e in task["expect"] if e not in files],
           "correct_folder": in_expected(files, task["expect"]), **metrics, **score}
    row.pop("tool_names", None)
    with out_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    print(f"[ab] {name} hidden={row['hidden_pass']} module={row['module_tests_pass']} "
          f"tokens={row['tokens_total']} uncached={row['tokens_uncached']} "
          f"cost={row['cost_usd']} before_edit={row['tool_calls_before_first_edit']} "
          f"route={row['route_calls']} cg={row['cg_calls']} missed={len(row['missed_files'])}", flush=True)


def cmd_validate(ns: argparse.Namespace) -> None:
    bank = load_bank()
    repo = Path(bank["repo"])
    wanted = set(ns.tasks.split(",")) if ns.tasks else None
    # The process id keeps the worktrees of parallel parts apart.
    wt = make_worktree(repo, bank["base"], "validate", f"base-{int(time.time())}-{os.getpid()}")
    rows = []
    for task in bank["tasks"]:
        if wanted and task["id"] not in wanted:
            continue
        score = run_hidden(wt, task)
        rows.append((task["id"], score["hidden_pass"], score["module_tests_pass"]))
        print(f"[validate] {task['id']} hidden_pass_on_base={score['hidden_pass']} "
              f"module_tests_pass={score['module_tests_pass']}", flush=True)
    bad = [r[0] for r in rows if r[1] or not r[2]]
    print("[validate] OK" if not bad else f"[validate] PROBLEM: {bad}")


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def cmd_report(ns: argparse.Namespace) -> None:
    rows = [json.loads(l) for l in (RESULTS / f"{ns.run}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    by = {}
    for r in rows:
        by.setdefault(r["task"], {})[r["arm"]] = r
    print("task  arm  hidden module folder before_edit tool_calls tokens_total uncached cost route")
    base, test = ns.arms.split(",")
    for task in sorted(by):
        for arm in (base, test):
            r = by[task].get(arm)
            if r:
                print(f"{task}  {arm:4} {r['hidden_pass']!s:6} {r['module_tests_pass']!s:6} {r['correct_folder']!s:6} "
                      f"{r['tool_calls_before_first_edit']:>11} {r['tool_calls']:>10} {r['tokens_total']:>12} "
                      f"{r['tokens_uncached']:>8} {r['cost_usd'] or 0:.4f} {r['route_calls']}")
    pairs = [(v[base], v[test]) for v in by.values() if base in v and test in v]
    if not pairs:
        return
    def ratio(key: str) -> float:
        off = sum(p[0][key] or 0 for p in pairs)
        on = sum(p[1][key] or 0 for p in pairs)
        return (off - on) / off if off else 0.0
    print(f"pairs={len(pairs)}")
    for key in ("tokens_total", "tokens_uncached", "cost_usd", "tool_calls", "tool_calls_before_first_edit"):
        print(f"saving {key}: {ratio(key) * 100:.1f}% (positive means arm {test} uses less)")
    wins = sum(1 for o, n in pairs if (n["cost_usd"] or 0) < (o["cost_usd"] or 0))
    print(f"pairs where arm {test} costs less: {wins}/{len(pairs)}")
    for arm, idx in ((base, 0), (test, 1)):
        print(f"{arm}: hidden pass {sum(p[idx]['hidden_pass'] for p in pairs)}/{len(pairs)}, "
              f"module pass {sum(p[idx]['module_tests_pass'] for p in pairs)}/{len(pairs)}, "
              f"correct folder {sum(p[idx]['correct_folder'] for p in pairs)}/{len(pairs)}")


COMPARE_KEYS = ("cost_usd", "tokens_total", "tokens_uncached", "num_turns", "tool_calls",
                "tool_calls_before_first_edit", "duration_ms")


def saving(pairs: list[tuple[float, float]]) -> float:
    """Part of the base sum that the test arm saves. Each pair is (base mean, test mean) of one task."""
    base = sum(p[0] for p in pairs)
    return (base - sum(p[1] for p in pairs)) / base if base else 0.0


def interval(pairs: list[tuple[float, float]], rounds: int = 10000, seed: int = 1) -> tuple[float, float]:
    """95% bootstrap interval of the saving. The tasks are the samples, not the single runs."""
    rng = random.Random(seed)
    values = sorted(saving(rng.choices(pairs, k=len(pairs))) for _ in range(rounds))
    return values[int(rounds * 0.025)], values[int(rounds * 0.975) - 1]


def compare_rows(rows: list[dict], base: str, test: str, groups: dict[str, str]) -> dict:
    """Compare two arms. Use only tasks that have the same number of runs in each arm."""
    by: dict[str, dict[str, list[dict]]] = {}
    for r in rows:
        if r.get("arm") in (base, test):
            by.setdefault(r["task"], {}).setdefault(r["arm"], []).append(r)
    full = {t: v for t, v in by.items() if len(v.get(base, [])) == len(v.get(test, []))}
    out = {"dropped": sorted(set(by) - set(full)), "sets": {}}
    names = {"all": sorted(full)}
    for t in sorted(full):
        names.setdefault(groups.get(t, "small"), []).append(t)
    for label, tasks in names.items():
        if not tasks:
            continue
        item: dict = {"tasks": len(tasks), "saving": {}, "arms": {}}
        for key in COMPARE_KEYS:
            pairs = [(mean([r[key] or 0 for r in full[t][base]]), mean([r[key] or 0 for r in full[t][test]]))
                     for t in tasks]
            item["saving"][key] = (saving(pairs), *interval(pairs))
        for arm in (base, test):
            runs = [r for t in tasks for r in full[t][arm]]
            item["arms"][arm] = {
                "runs": len(runs), "cost": sum(r["cost_usd"] or 0 for r in runs),
                "no_cost": sum(r["cost_usd"] is None for r in runs),
                "hidden_fail": sum(not r["hidden_pass"] for r in runs),
                "module_fail": sum(not r["module_tests_pass"] for r in runs),
                "missed_files": sum(len(r.get("missed_files", [])) for r in runs),
                "cg_runs": sum(r.get("cg_calls", 0) > 0 for r in runs),
                "cg_calls": sum(r.get("cg_calls", 0) for r in runs),
                "cg_result_chars": sum(r.get("cg_result_chars", 0) for r in runs),
                "index_s": mean([r.get("index_s", 0) for r in runs])}
        out["sets"][label] = item
    return out


def cmd_compare(ns: argparse.Namespace) -> None:
    lines = (RESULTS / f"{ns.run}.jsonl").read_text(encoding="utf-8").splitlines()
    base, test = ns.arms.split(",")
    groups = {t["id"]: t["group"] for t in load_bank()["tasks"] if t.get("group")}
    result = compare_rows([json.loads(l) for l in lines if l.strip()], base, test, groups)
    if result["dropped"]:
        print(f"not complete, not used: {result['dropped']}")
    for label, item in result["sets"].items():
        print(f"== {label}: {item['tasks']} tasks. A positive saving means that {test} uses less.")
        for key, (value, low, high) in item["saving"].items():
            print(f"  {key:30} {value * 100:6.1f}%  [{low * 100:.1f}, {high * 100:.1f}]")
        for arm, a in item["arms"].items():
            print(f"  {arm}: " + " ".join(f"{k}={round(v, 3)}" for k, v in a.items()))
    whole = result["sets"].get("all")
    if whole:
        cost = whole["saving"]["cost_usd"][0]
        worse = whole["arms"][test]["hidden_fail"] > whole["arms"][base]["hidden_fail"]
        print(f"stop rule (cost at least 10% lower, no more hidden failures): {'PASS' if cost >= 0.10 and not worse else 'FAIL'}")


DENY_MARK = "claimed by another live session"
CONTEXT_MARK = "[matricis data"


def cmd_parallel(ns: argparse.Namespace) -> None:
    """Start several agents at the same time on one repo. Each has its own worktree."""
    bank = load_bank()
    repo = Path(bank["repo"])
    briefs = ns.briefs.split(",")
    RESULTS.mkdir(parents=True, exist_ok=True)
    procs = []
    for brief in briefs:
        name = f"{brief}-{ns.arm}"
        wt = make_worktree(repo, bank["base"], ns.run, name)
        text = (HOME / "parallel" / f"{brief}.md").read_text(encoding="utf-8")
        log = RESULTS / f"{ns.run}-{name}.stream.jsonl"
        args, env = agent_command(ns.arm, ns.model)
        out = log.open("w", encoding="utf-8")
        proc = subprocess.Popen(args, cwd=wt, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        proc.stdin.write(text)
        proc.stdin.close()
        procs.append((brief, name, wt, log, proc, out, time.time()))
        print(f"[parallel] {name} started", flush=True)
        time.sleep(ns.stagger)
    for brief, name, wt, log, proc, out, started in procs:
        try:
            proc.wait(timeout=AGENT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
        out.close()
    rows = []
    for brief, name, wt, log, proc, out, started in procs:
        text = log.read_text(encoding="utf-8", errors="replace")
        files = changed_files(wt)
        diff = full_diff(wt)
        (RESULTS / f"{ns.run}-{name}.diff").write_text(diff, encoding="utf-8")
        row = {"run": ns.run, "brief": brief, "arm": ns.arm, "model": ns.model, "exit": proc.returncode,
               "changed_files": files, "deny_mentions": text.count(DENY_MARK),
               "context_mentions": text.count(CONTEXT_MARK), **parse_stream(log)}
        row.pop("tool_names", None)
        rows.append(row)
    seen: dict[str, list[str]] = {}
    for row in rows:
        for f in row["changed_files"]:
            seen.setdefault(f, []).append(row["brief"])
    shared = {f: b for f, b in seen.items() if len(b) > 1}
    # Apply the diffs one after the other on a clean base to count real conflicts.
    check = make_worktree(repo, bank["base"], ns.run, f"merge-check-{ns.arm}")
    conflicts = []
    for row in rows:
        patch = RESULTS / f"{ns.run}-{row['brief']}-{ns.arm}.diff"
        if patch.stat().st_size == 0:
            continue
        res = sh(["git", "-C", str(check), "apply", "--3way", "--ignore-whitespace", str(patch)], check=False)
        if res.returncode != 0:
            conflicts.append({"brief": row["brief"], "stderr": res.stderr[-800:]})
    summary = {"run": ns.run, "kind": "parallel_summary", "shared_files": shared,
               "apply_conflicts": conflicts, "rows": rows}
    with (RESULTS / f"{ns.run}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary) + "\n")
    for row in rows:
        print(f"[parallel] {row['brief']} files={row['changed_files']} deny={row['deny_mentions']} "
              f"context={row['context_mentions']} tokens={row['tokens_total']} cost={row['cost_usd']}")
    print(f"[parallel] shared files: {shared}")
    print(f"[parallel] apply conflicts: {[c['brief'] for c in conflicts]}")


def cmd_clean(ns: argparse.Namespace) -> None:
    repo = Path(load_bank()["repo"])
    root = WT_ROOT / ns.run
    for wt in sorted(root.glob("*")) if root.exists() else []:
        junction = wt / "node_modules"
        if junction.exists():
            os.rmdir(junction)  # removes the junction only, never the target
        sh(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], check=False)
    for line in sh(["git", "-C", str(repo), "branch", "--list", f"ab/{ns.run}/*"]).stdout.splitlines():
        sh(["git", "-C", str(repo), "branch", "-D", line.strip().lstrip("*+ ")], check=False)
    print(f"[clean] {ns.run} done")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("--run", required=True)
    p.add_argument("--tasks")
    p.add_argument("--arms", default="off,on")
    p.add_argument("--model", default="sonnet")
    p.add_argument("--reps", type=int, default=1)
    pp = sub.add_parser("parallel")
    pp.add_argument("--run", required=True)
    pp.add_argument("--briefs", default="W1,W2,W3")
    pp.add_argument("--arm", default="on")
    pp.add_argument("--model", default="sonnet")
    pp.add_argument("--stagger", type=int, default=20)
    v = sub.add_parser("validate")
    v.add_argument("--tasks")
    for name in ("report", "compare", "clean"):
        q = sub.add_parser(name)
        q.add_argument("--run", required=True)
        if name != "clean":
            q.add_argument("--arms", default="off,on")
    ns = parser.parse_args()
    {"run": cmd_run, "parallel": cmd_parallel, "validate": cmd_validate, "report": cmd_report, "compare": cmd_compare, "clean": cmd_clean}[ns.cmd](ns)


if __name__ == "__main__":
    sys.exit(main())
