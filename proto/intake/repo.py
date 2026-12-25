"""Access to the target repository. Standard library only.

The working tree of the owner can be old or dirty. This module exports one commit to a private folder, and the call that
answers a question reads that copy. Nothing here changes the repository of the owner or the remote repository.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import tarfile
import threading
from pathlib import Path

_EXPORT = threading.Lock()  # Two threads can want the same commit at the same time.


class RepoError(Exception):
    """A git command failed."""


def git(repo: Path, *args: str, timeout: int = 60) -> str:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=timeout, env=env,
                              stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, FileNotFoundError) as error:
        raise RepoError(f"git {args[0]}: {error}") from error
    if done.returncode:
        raise RepoError(f"git {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return done.stdout.decode("utf-8", errors="replace").strip()


def export(repo: Path, ref: str, cache: Path, skip: tuple[str, ...] = ()) -> tuple[str, Path]:
    """Write the files of `ref` to the cache, without the paths in `skip`. Return the commit and the folder."""
    commit = base_commit(repo, ref)
    name = commit
    if skip:
        name += "-" + hashlib.sha256("\n".join(sorted(skip)).encode()).hexdigest()[:8]
    target = cache / name
    with _EXPORT:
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


def line_counter(folder: Path):
    """Return a function that gives the number of lines of a file in `folder`, or None."""
    root = folder.resolve()

    def count(path: str) -> int | None:
        full = (root / path).resolve()
        if not full.is_relative_to(root) or not full.is_file():
            return None
        return len(full.read_bytes().splitlines())
    return count


def base_commit(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def newest(repo: Path, ref: str, folder: Path) -> tuple[Path, str]:
    """Get the branches of the remote repository into a repository of the bot in `folder`. Return its place and the ref.

    The local copy of the owner can be some weeks old. This does not change it: the new objects go into `folder` only.
    """
    if not ref.startswith("origin/"):
        return repo, ref  # The owner selected a local ref, so the local copy is correct.
    if not (folder / "HEAD").is_file():
        folder.mkdir(parents=True, exist_ok=True)
        git(folder, "init", "-q", "--bare")
        objects = (repo / git(repo, "rev-parse", "--git-path", "objects")).resolve()
        (folder / "objects" / "info" / "alternates").write_bytes(objects.as_posix().encode() + b"\n")
    git(folder, "fetch", "-q", "--no-tags", "--prune", "--no-auto-gc", git(repo, "remote", "get-url", "origin"),
        "+refs/heads/*:refs/heads/*", timeout=120)
    return folder, "refs/heads/" + ref.removeprefix("origin/")


def github(folder: Path, *args: str) -> str:
    """Run the GitHub command line. It uses the sign-in of the owner."""
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    try:
        done = subprocess.run(["gh", *args], cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, env=env)
    except (subprocess.TimeoutExpired, FileNotFoundError) as error:
        raise RepoError(f"gh {args[0]}: {error}") from error
    if done.returncode:
        raise RepoError(f"gh {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return done.stdout.decode("utf-8", errors="replace").strip()
