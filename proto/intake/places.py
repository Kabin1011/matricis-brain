"""Find the folder where an agent works, and see if its files changed. Standard library only."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from repo import RepoError, git

TASK = re.compile(r"\bT-\d{4}", re.I)


def worktrees(folder) -> dict:
    """Return the worktrees of this repository, without `folder`, and the branch of each one."""
    try:
        lines = git(folder, "worktree", "list", "--porcelain").splitlines()
        top = Path(git(folder, "rev-parse", "--show-toplevel")).resolve()
    except (RepoError, OSError):
        return {}
    found, tree = {}, None
    for line in lines:
        name, _, value = line.partition(" ")
        if name == "worktree":
            tree = Path(value).resolve()
            found[tree] = ""
        elif name == "branch":
            found[tree] = value
    return {tree: branch for tree, branch in found.items() if tree != top and tree.is_dir()}


def find(folder, task, known=None) -> Path:
    """Return the folder where the agent works: the worktree that it made, or the one that has the id of the task in its name."""
    trees = worktrees(folder)
    if known and Path(known).resolve() in trees:
        return Path(known)
    name = re.compile(re.escape(task) + r"(?!\d)", re.I)
    named = [tree for tree, branch in trees.items() if name.search(tree.name) or name.search(branch)]
    return named[0] if len(named) == 1 else Path(folder)


def contents(folder, base="") -> tuple | None:
    """Return the commit `base` and the content of each file that is different from it. A commit of the same files changes nothing."""
    try:
        base = base or git(folder, "rev-parse", "HEAD")
        top = Path(git(folder, "rev-parse", "--show-toplevel"))
        names = git(top, "diff", "--name-only", "-z", base).split("\0")
        names += git(top, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
        return base, {name: hashlib.sha256((top / name).read_bytes()).hexdigest() if (top / name).is_file() else ""
                      for name in names if name}
    except (RepoError, OSError):
        return None


class Watch:
    """Compare the state before and after one turn of an agent."""

    def __init__(self, folder, place, task: str):
        self._folder, self._place, self._task = folder, place, task
        self._trees, self._before = worktrees(folder), contents(place)

    def end(self) -> dict:
        """Return if the files changed (None if git cannot say it), and the worktree of the agent ("" for the repository)."""
        folder, place, before = self._folder, self._place, self._before
        now = find(folder, self._task, place)
        # A worktree with the id of a different task belongs to an agent that works at the same time.
        new = [tree for tree, branch in worktrees(folder).items() if tree not in self._trees and not TASK.search(f"{tree.name} {branch}")]
        now = new[0] if now == folder and len(new) == 1 else now
        changed = now != place or (None if before is None else contents(place, before[0]) != before)
        return {"changed": changed, "place": str(now) if now != folder else ""}
