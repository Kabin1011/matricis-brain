"""Access to the target repository. Standard library only.

The working tree of the owner can be old or dirty. This module exports one commit to a private
folder, and the code steps read that copy. The build step gets its own small repository.
Nothing here changes the repository of the owner. Only `push` changes the remote repository.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tarfile
import threading
from pathlib import Path

# A name with a slash, for example "feat/new-page". A file path also matches, so git decides.
_BRANCH = re.compile(r"(?<![\w./:-])[A-Za-z][\w.-]*(?:/[\w.-]+)+")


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


def base_commit(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def base(repo: Path, text: str, ref: str) -> str:
    """Return the first branch in `text` that the local copy has from the remote. If there is none, return `ref`."""
    for name in _BRANCH.findall(text):
        name = "origin/" + name.rstrip(".").removeprefix("origin/")
        try:
            git(repo, "rev-parse", "--verify", "--end-of-options", f"refs/remotes/{name}^{{commit}}")
        except RepoError:
            continue
        return name
    return ref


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


def is_old(repo: Path, ref: str, commit: str) -> bool:
    """Return True when the remote branch has a different commit than the local copy of it."""
    if not ref.startswith("origin/"):
        return False
    try:
        line = git(repo, "ls-remote", "origin", "refs/heads/" + ref.removeprefix("origin/"))
    except RepoError:
        return False  # The remote was not reachable, so nothing is known.
    return bool(line) and line.split()[0] != commit


def _remove(folder: Path) -> None:
    def retry(function, path, _):
        os.chmod(path, stat.S_IWRITE)  # Git makes its files read-only, and Windows then refuses to delete them.
        function(path)
    if folder.exists():
        shutil.rmtree(folder, onexc=retry)


def workspace(repo: Path, commit: str, branch: str, folder: Path) -> None:
    """Make a separate repository with one new branch at `commit`. The repository of the owner does not change."""
    _remove(folder)
    folder.mkdir(parents=True)
    git(folder, "init", "-q")
    # Read the objects of the owner's repository in place. This needs no copy and no fetch.
    objects = (repo / git(repo, "rev-parse", "--git-path", "objects")).resolve()
    (folder / ".git" / "objects" / "info" / "alternates").write_bytes(objects.as_posix().encode() + b"\n")
    for name in ("user.name", "user.email", "remote.origin.url"):
        try:
            value = git(repo, "config", name)
        except RepoError:
            continue
        git(folder, "config", name, value)
    if "remote.origin.url" in git(folder, "config", "--list"):
        git(folder, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    git(folder, "checkout", "-q", "-b", branch, commit, timeout=300)


def ignore_new_files(folder: Path) -> None:
    """Keep the files that a command made out of the commit, for example a cache."""
    names = [name for name in git(folder, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if name]
    with (folder / ".git" / "info" / "exclude").open("a", encoding="utf-8", newline="\n") as file:
        file.writelines("/" + re.sub(r"([\\*?\[\]#! ])", r"\\\1", name) + "\n" for name in names)


def changes(folder: Path, commit: str) -> list[tuple[str, str]]:
    """Stage all changes. Return the state letter and the path of each file that differs from `commit`."""
    git(folder, "add", "-A", timeout=300)
    lines = git(folder, "diff", "--cached", "--name-status", "--no-renames", "-z", commit).split("\0")
    return list(zip(lines[::2], lines[1::2]))


def diff(folder: Path, commit: str) -> str:
    """Return the staged change as text."""
    return git(folder, "diff", "--cached", "--no-renames", "--no-ext-diff", commit, timeout=300)


def matches(files: list[tuple[str, str]], patterns) -> bool:
    """True if a changed file matches a pattern such as "src/*". A star also matches the folders below."""
    return any(fnmatch.fnmatchcase(path, pattern) for _, path in files for pattern in patterns)


def undo_unstaged(folder: Path) -> list[str]:
    """Put back the files that a check changed after `changes`. Return their paths."""
    names = [name for name in git(folder, "diff", "--name-only", "-z").split("\0") if name]
    if names:
        git(folder, "checkout", "-q", "--", ".", timeout=300)
    ignore_new_files(folder)
    return names


def save(folder: Path, message: str) -> str:
    """Commit the staged changes. Return the commit. When nothing is new, return the last one."""
    if git(folder, "diff", "--cached", "--name-only", "HEAD"):
        git(folder, "commit", "-q", "-m", message, timeout=300)
    return git(folder, "rev-parse", "HEAD")


def github(folder: Path, *args: str, text: str = "") -> str:
    """Run the GitHub command line. It uses the sign-in of the owner."""
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    try:
        done = subprocess.run(["gh", *args], cwd=folder, input=text.encode(), capture_output=True, timeout=120, env=env)
    except (subprocess.TimeoutExpired, FileNotFoundError) as error:
        raise RepoError(f"gh {args[0]}: {error}") from error
    if done.returncode:
        raise RepoError(f"gh {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return done.stdout.decode("utf-8", errors="replace").strip()


def push(folder: Path, branch: str) -> None:
    """Send the new branch to the remote repository. It never forces."""
    git(folder, "push", "-q", "origin", f"refs/heads/{branch}:refs/heads/{branch}", timeout=300)
