"""Read-only access to the target repository. Standard library only.

The working tree of the owner can be old or dirty. This module exports one commit to a private
folder, and the code step reads that copy. It changes nothing in the repository.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tarfile
from pathlib import Path

# A name with a slash, for example "feat/new-page". A file path also matches, so git decides.
_BRANCH = re.compile(r"(?<![\w./:-])[A-Za-z][\w.-]*(?:/[\w.-]+)+")


class RepoError(Exception):
    """A git command failed."""


def git(repo: Path, *args: str, timeout: int = 60) -> str:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=timeout, env=env)
    except (subprocess.TimeoutExpired, FileNotFoundError) as error:
        raise RepoError(f"git {args[0]}: {error}") from error
    if done.returncode:
        raise RepoError(f"git {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return done.stdout.decode("utf-8", errors="replace").strip()


def export(repo: Path, ref: str, cache: Path, skip: tuple[str, ...] = ()) -> tuple[str, Path]:
    """Write the files of `ref` to the cache, without the paths in `skip`. Return the commit and the folder."""
    commit = git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    name = commit
    if skip:
        name += "-" + hashlib.sha256("\n".join(sorted(skip)).encode()).hexdigest()[:8]
    target = cache / name
    if target.is_dir():
        return commit, target
    cache.mkdir(parents=True, exist_ok=True)
    archive, partial = cache / f"{name}.tar", cache / f"{name}.partial"
    git(repo, "archive", "--format=tar", "-o", str(archive), commit,
        "--", ".", *[f":(exclude,top){path}" for path in skip], timeout=300)
    with tarfile.open(archive) as tar:
        tar.extractall(partial, filter="data")
    archive.unlink()
    partial.rename(target)
    return commit, target


def branch_facts(repo: Path, text: str) -> dict[str, str]:
    """Check each name in the chat that looks like a branch. Return one fact for each name."""
    names = sorted({name.rstrip(".") for name in _BRANCH.findall(text)})
    if not names:
        return {}
    try:
        heads = git(repo, "ls-remote", "--heads", "origin")
        source = "the remote repository, read now"
    except RepoError:
        heads = git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/remotes")
        source = "the local copy, the remote was not reachable"
    known = {}
    for line in heads.splitlines():
        commit, ref = line.split(maxsplit=1)
        known[re.sub(r"^refs/(heads|remotes/[^/]+)/", "", ref)] = commit
    facts = {}
    for name in names:
        if name in known:
            facts[name] = f"Branch {name} exists at {known[name][:8]} ({source})."
        elif "." not in name.rsplit("/", 1)[-1]:
            facts[name] = f"Branch {name} does not exist ({source})."
    return facts


def line_counter(folder: Path):
    """Return a function that gives the number of lines of a file in `folder`, or None."""
    root = folder.resolve()

    def count(path: str) -> int | None:
        full = (root / path).resolve()
        if not full.is_relative_to(root) or not full.is_file():
            return None
        return len(full.read_bytes().splitlines())
    return count
