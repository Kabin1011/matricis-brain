"""Calculate how many runs an A/B test of the cost needs. Standard library only. No model and no network.

The program reads the results of earlier A/B runs (`*.jsonl`) and measures how much the cost changes between runs of the same
task and arm. Then it prints the runs for each arm that a new test needs. The output has numbers only.

Method: the logarithm of the cost, tasks as pairs. The variance of the result with T tasks and R runs for each task and arm is
(D + 2 * W / R) / T. W is the variance between runs of one task and arm. D is the variance of the true effect between tasks.
A test needs (1.96 + 0.84)^2 * variance <= effect^2 for a power of 80 % and a two-sided error of 5 %.

Usage: python bench/ab/power.py FOLDER_OF_RESULTS
"""
from __future__ import annotations

import collections
import json
import math
import statistics
import sys
from pathlib import Path

Z = (1.96 + .8416) ** 2
EFFECTS = (.04, .06, .08, .10, .13, .20)


def rows(folder: Path) -> list[dict]:
    found = []
    for path in sorted(folder.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            cost = row.get("cost_usd", row.get("cost")) if isinstance(row, dict) else None
            if cost and "task" in row and "arm" in row:
                found.append({"run": path.stem, "task": row["task"], "arm": row["arm"], "cost": cost})
    return found


def within(found: list[dict]) -> tuple[float, int]:
    """Return the variance between runs of one task and arm (logarithm), and its degrees of freedom."""
    cells = collections.defaultdict(list)
    for row in found:
        cells[row["run"], row["task"], row["arm"]].append(math.log(row["cost"]))
    total = free = 0
    for values in cells.values():
        if len(values) > 1:
            total += statistics.variance(values) * (len(values) - 1)
            free += len(values) - 1
    return (total / free if free else math.nan), free


def between(found: list[dict], one: str, two: str, noise: float) -> float:
    """Return the variance of the true effect between tasks."""
    cells = collections.defaultdict(lambda: collections.defaultdict(list))
    for row in found:
        cells[row["task"]][row["arm"]].append(math.log(row["cost"]))
    full = [cell for cell in cells.values() if cell[one] and cell[two]]
    if len(full) < 3:
        return math.nan
    seen = statistics.variance([statistics.mean(cell[two]) - statistics.mean(cell[one]) for cell in full])
    return max(0.0, seen - statistics.mean(noise / len(cell[one]) + noise / len(cell[two]) for cell in full))


def runs(effect: float, noise: float, spread: float, repeats: int) -> int:
    """Return the runs for each arm, with `repeats` runs of each task."""
    tasks = math.ceil(Z * (spread + 2 * noise / repeats) / math.log(1 - effect) ** 2)
    return tasks * repeats


def main() -> None:
    found = rows(Path(sys.argv[1]))
    for run in sorted({row["run"] for row in found}):
        own = [row for row in found if row["run"] == run]
        noise, free = within(own)
        arms = collections.Counter(row["arm"] for row in own)
        print(json.dumps({"run": run, "rows": len(own), "arms": arms, "mean_cost": round(statistics.mean(row["cost"] for row in own), 3),
                          "within_sd_percent": round(100 * math.sqrt(noise), 1) if free else None, "free": free}))
        if free < 10:
            continue
        for one, two in ((a, b) for a in sorted(arms) for b in sorted(arms) if a < b):
            spread = between(own, one, two, noise)
            if not math.isnan(spread):
                print(json.dumps({"pair": f"{one}/{two}", "effect_sd_between_tasks_percent": round(100 * math.sqrt(spread), 1),
                                  "runs_for_each_arm": {f"{effect:.0%}": {f"{r} a task": runs(effect, noise, spread, r) for r in (1, 3, 5)}
                                                        for effect in EFFECTS}}))
    noise, free = within(found)
    print(json.dumps({"all": len(found), "within_sd_percent": round(100 * math.sqrt(noise), 1) if free else None, "free": free}))


if __name__ == "__main__":
    main()
