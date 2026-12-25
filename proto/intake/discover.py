"""Find the repositories that the sessions of Claude Code and Codex use. Standard library only.

The daemon writes each repository to `matricis.db`. This module only reads that file. A repository that it finds can get
tasks at once.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import pipeline
from repo import RepoError, git
from store import Store

MAX_FOUND = 20

def home() -> Path:
    """Return the data folder of the daemon."""
    return Path(os.environ.get("MATRICIS_HOME") or Path.home() / ".matricis" / "app")


def _same(path) -> str:
    return os.path.normcase(os.path.abspath(path))


def usable(root: Path) -> bool:
    """False for a worktree, a submodule, a temporary copy and a folder of a tool."""
    if not (root / ".git").is_dir() or any(part.startswith(".") for part in root.parts):
        return False
    temp = _same(tempfile.gettempdir())
    return not _same(root).startswith(temp + os.sep)


def known_roots(database: Path) -> list[Path]:
    """Return the repositories that the daemon knows, last used first."""
    if not database.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            rows = db.execute("SELECT r.root_path FROM repo r LEFT JOIN session s ON s.repo_id=r.repo_id "
                              "GROUP BY r.repo_id ORDER BY max(coalesce(s.last_seen_at, r.created_at)) DESC").fetchall()
    except sqlite3.Error:
        return []  # The daemon is busy, or its file is from an older version. The next look is soon.
    return [Path(row[0]) for row in rows]


def base_ref(root: Path) -> str:
    """Return the main branch of the remote, or the present branch if there is no remote. "" without a commit."""
    tries = []
    for args in (("refs/remotes/origin/HEAD",), ("HEAD",)):
        try:
            tries.append(git(root, "symbolic-ref", "-q", "--short", *args))
        except RepoError:
            pass
        if args[0] != "HEAD":
            tries += ["origin/main", "origin/master"]
    for ref in tries:
        try:
            git(root, "rev-parse", "--verify", "-q", "--end-of-options", ref + "^{commit}")
            return ref
        except RepoError:
            continue
    return ""


class Finder:
    """The repositories of `bot.json` and the ones that the sessions use."""

    def __init__(self, store: Store, settings: Path, read, database: Path | None = None):
        """`read` returns the repositories of the settings file. It raises an error when the file has a fault."""
        self.store, self._settings, self._read = store, settings, read
        self._database = database or home() / "matricis.db"
        self._changed, self._file = 0.0, []
        self._found = json.loads(store.get("found", "{}"))
        for entry in self._found.values():
            if Path(entry["path"]).is_dir():
                self._examine(entry)

    def _keep(self) -> None:
        self.store.set("found", json.dumps(self._found))

    @staticmethod
    def _examine(entry: dict) -> None:
        """The remote or the main branch can be different now."""
        root = Path(entry["path"])
        entry["ref"] = base_ref(root) or entry["ref"]

    def look(self) -> list[str]:
        """Read the settings file again if it changed, and add new repositories. Return the new names."""
        changed = self._settings.stat().st_mtime
        if changed != self._changed:
            self._file = self._read()
            self._changed = changed
        taken = {_same(config.repo) for config in self._file} | {_same(entry["path"]) for entry in self._found.values()}
        new, room = [], MAX_FOUND - sum(Path(entry["path"]).is_dir() for entry in self._found.values())
        for root in known_roots(self._database):
            if len(new) >= room:
                break
            if _same(root) in taken or not usable(root) or not (ref := base_ref(root)):
                continue
            taken.add(_same(root))
            name = self._name(root.name)
            self._found[name] = {"path": str(root), "ref": ref, "hidden": False}
            new.append(name)
        if new:
            self._keep()
        return new

    def _name(self, folder: str) -> str:
        """Return a name that fits in a button and that no other repository has."""
        base = re.sub(r"[^A-Za-z0-9_.-]+", "-", folder).strip("-")[:26] or "repo"
        used = {name.lower() for name in [*self._found, *(config.name for config in self._file)]}
        return next(name for name in [base, *(f"{base}-{number}" for number in range(2, 100))] if name.lower() not in used)

    def get(self, name: str) -> pipeline.Config | None:
        """Return the settings of a repository, also of a hidden one: its tasks can still go on."""
        for config in self._file:
            if config.name == name:
                return config
        entry = self._found.get(name)
        if entry is None or not Path(entry["path"]).is_dir():
            return None
        for config in self._file:
            if _same(config.repo) == _same(entry["path"]):
                return config  # The owner wrote it in the settings file later.
        return pipeline.Config(Path(entry["path"]), entry["ref"], name=name)

    def configs(self) -> dict[str, pipeline.Config]:
        """Return the repositories that the owner can select."""
        found = [self.get(name) for name, entry in self._found.items() if not entry["hidden"]]
        return {config.name: config for config in [*self._file, *(config for config in found if config)]}

    def first(self) -> str:
        return self._file[0].name if self._file else ""

    def rows(self) -> list[dict]:
        """Return all repositories for the app and for the list in Telegram."""
        rows = [{"name": config.name, "path": str(config.repo), "found": False, "hidden": False} for config in self._file]
        names = {_same(config.repo) for config in self._file}
        return rows + [{"name": name, "path": entry["path"], "found": True, "hidden": entry["hidden"]}
                       for name, entry in self._found.items()
                       if _same(entry["path"]) not in names and Path(entry["path"]).is_dir()]

    def hide(self, name: str, hidden: bool) -> bool:
        if name not in self._found:
            return False
        self._found[name]["hidden"] = hidden
        self._keep()
        return True
