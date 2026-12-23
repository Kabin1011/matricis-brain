"""A/B runner: one coding task, more arms.

Arms: off (route off), on (route on: MCP tool and injection), lean (route off and a lean
agent profile: 6 built-in tools, no skills or slash commands, dynamic prompt sections in
the first user message for cache reuse across worktrees). The coordination hooks stay
active in all arms.

Each run of a task and an arm gets its own git worktree of the target repo. The agent is
`claude -p` with stream-json output. After the agent stops, a hidden acceptance test is
copied into the worktree and run together with the existing tests of the module.

Private data (task bank, hidden tests, transcripts, results) stays in
%USERPROFILE%\\.matricis\\ab. This file holds no task text. Standard library only.

Usage:
  python bench/ab/ab.py validate                      # hidden tests must fail on the base commit
  python bench/ab/ab.py run --run R1 [--tasks T01,T02] [--arms off,on] [--model sonnet]
  python bench/ab/ab.py parallel --run P1 [--briefs W1,W2,W3] [--arm on]
  python bench/ab/ab.py report --run R1 [--arms off,on]
  python bench/ab/ab.py clean --run R1                # remove the worktrees and branches of a run
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("MATRICIS_AB_HOME", Path.home() / ".matricis" / "ab"))
TASKS_FILE = HOME / "tasks" / "tasks.json"
HIDDEN_DIR = HOME / "tasks" / "hidden"
WT_ROOT = HOME / "wt"
RESULTS = HOME / "results"
HIDDEN_REL = "__ab__"  # tasks.json "hidden_rel" sets the folder in the target repo
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
ROUTE_TOOL = "mcp__matricis__matricis_route"
LEAN_TOOLS = "Bash,Edit,Glob,Grep,Read,Write"
LEAN_FLAGS = ["--tools", LEAN_TOOLS, "--disable-slash-commands", "--exclude-dynamic-system-prompt-sections"]
AGENT_TIMEOUT_S = 20 * 60
TEST_TIMEOUT_S = 10 * 60


def load_bank() -> dict:
    global HIDDEN_REL
    bank = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    HIDDEN_REL = bank.get("hidden_rel", HIDDEN_REL)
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
    modules = repo / "node_modules"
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
        if path.startswith(HIDDEN_REL) or path.startswith("node_modules"):
            continue
        files.append(path)
    return sorted(files)


def full_diff(wt: Path) -> str:
    """Diff of tracked and new files against the base commit."""
    sh(["git", "-C", str(wt), "add", "-A", "-N", "."], check=False)
    return sh(["git", "-C", str(wt), "diff"], check=False).stdout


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
    edited: set[str] = set()
    names: list[str] = []
    result: dict = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if item.get("type") == "assistant":
            for block in item.get("message", {}).get("content", []) or []:
                if block.get("type") != "tool_use":
                    continue
                name = block.get("name", "")
                names.append(name)
                if name == ROUTE_TOOL:
                    route_calls += 1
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
        "tool_names": names,
        "tokens": tokens,
        "tokens_total": sum(tokens.values()),
        "tokens_uncached": tokens["input_tokens"] + tokens["output_tokens"] + tokens["cache_creation_input_tokens"],
        "cost_usd": result.get("total_cost_usd"),
        "num_turns": result.get("num_turns"),
        "duration_ms": result.get("duration_ms"),
        "is_error": result.get("is_error"),
        "subtype": result.get("subtype"),
    }


def mcp_config(arm: str) -> str:
    if arm == "on":
        exe = shutil.which("matricis") or "matricis"
        servers = {"matricis": {"command": exe, "args": ["mcp"]}}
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
    # The prompt goes through stdin. A .cmd shim cuts a command line at a newline.
    args = [which("claude"), "-p", "--model", model, "--output-format", "stream-json",
            "--verbose", "--max-turns", "60", "--permission-mode", "acceptEdits",
            "--strict-mcp-config", "--mcp-config", mcp_config(arm),
            "--allowedTools", ",".join(allowed)]
    if arm == "lean":
        args += LEAN_FLAGS
    env = dict(os.environ)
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


def cmd_run(ns: argparse.Namespace) -> None:
    bank = load_bank()
    repo = Path(bank["repo"])
    wanted = set(ns.tasks.split(",")) if ns.tasks else None
    arms = ns.arms.split(",")
    RESULTS.mkdir(parents=True, exist_ok=True)
    out_file = RESULTS / f"{ns.run}.jsonl"
    for task in bank["tasks"]:
        if wanted and task["id"] not in wanted:
            continue
        order = arms if (int(task["id"][1:]) % 2 == 0 or len(arms) == 1) else list(reversed(arms))
        for arm in order:
            name = f"{task['id']}-{arm}"
            print(f"[ab] {ns.run} {name} start", flush=True)
            wt = make_worktree(repo, bank["base"], ns.run, name)
            log = RESULTS / f"{ns.run}-{name}.stream.jsonl"
            started = time.time()
            code = run_agent(wt, task["prompt"] + bank.get("prompt_suffix", ""), arm, ns.model, log)
            metrics = parse_stream(log)
            files = changed_files(wt)
            (RESULTS / f"{ns.run}-{name}.diff").write_text(full_diff(wt), encoding="utf-8")
            score = run_hidden(wt, task)
            row = {"run": ns.run, "task": task["id"], "arm": arm, "model": ns.model, "exit": code,
                   "wall_s": round(time.time() - started, 1), "changed_files": files,
                   "exact_file": all(e in files for e in task["expect"]),
                   "correct_folder": in_expected(files, task["expect"]), **metrics, **score}
            row.pop("tool_names", None)
            with out_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
            print(f"[ab] {name} hidden={row['hidden_pass']} module={row['module_tests_pass']} "
                  f"tokens={row['tokens_total']} uncached={row['tokens_uncached']} "
                  f"cost={row['cost_usd']} before_edit={row['tool_calls_before_first_edit']} "
                  f"route={row['route_calls']} folder={row['correct_folder']}", flush=True)


def cmd_validate(ns: argparse.Namespace) -> None:
    bank = load_bank()
    repo = Path(bank["repo"])
    wt = make_worktree(repo, bank["base"], "validate", f"base-{int(time.time())}")
    rows = []
    for task in bank["tasks"]:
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
    pp = sub.add_parser("parallel")
    pp.add_argument("--run", required=True)
    pp.add_argument("--briefs", default="W1,W2,W3")
    pp.add_argument("--arm", default="on")
    pp.add_argument("--model", default="sonnet")
    pp.add_argument("--stagger", type=int, default=20)
    sub.add_parser("validate")
    for name in ("report", "clean"):
        q = sub.add_parser(name)
        q.add_argument("--run", required=True)
        if name == "report":
            q.add_argument("--arms", default="off,on")
    ns = parser.parse_args()
    {"run": cmd_run, "parallel": cmd_parallel, "validate": cmd_validate, "report": cmd_report, "clean": cmd_clean}[ns.cmd](ns)


if __name__ == "__main__":
    sys.exit(main())
