"""Deterministic summaries of routing units. No LLM. Standard library only.

A summary is plain text. FTS5 indexes it, and the router returns it to the agent.
The same input always gives the same text and the same source hash.

Sections, in order of priority:
  unit, manifest name and description, README first paragraph, symbols, files,
  imports, imported by, tests.

Symbols are stored as lower-case words ("refreshLoginToken" gives "refresh login token").
One form then serves camelCase, PascalCase and snake_case names.

This module reuses the unit rules, the symbol rules and the import rules of week 0.
It does not copy them.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

_W0 = Path(__file__).resolve().parents[2] / "week0"
if str(_W0) not in sys.path:
    sys.path.insert(0, str(_W0))

from matricis_w0 import routing  # noqa: E402

MAX_SUMMARY_CHARS = 1500
MAX_README_CHARS = 300
MAX_SYMBOLS = 40
# Character budget of each section. The sum is a little above the maximum.
# The final cut removes the lowest-priority text at the end.
BUDGET = {"unit": 80, "manifest": 250, "symbols": 500, "files": 180, "imports": 100,
          "imported_by": 100, "tests": 70}
MAX_LISTED_UNITS = 12
_TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|[._-](test|spec)\.|(^|/)test_|_test\.")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _git(repo: str, *args: str) -> bytes:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def head_sha(repo: str) -> str:
    """Return the commit SHA of HEAD."""
    return _git(repo, "rev-parse", "HEAD").decode().strip()


def git_blobs(repo: str) -> dict[str, str]:
    """Return {tracked path: git blob hash} from `git ls-files -s`."""
    blobs: dict[str, str] = {}
    for item in _git(repo, "ls-files", "-s", "-z").decode("utf-8", errors="replace").split("\0"):
        if not item:
            continue
        meta, _, path = item.partition("\t")
        fields = meta.split()
        if len(fields) >= 2:
            blobs[path] = fields[1]
    return blobs


def source_hash(paths: list[str], blobs: dict[str, str]) -> str:
    """sha256 over the sorted (path, blob hash) pairs of the given files."""
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(f"{path}\0{blobs.get(path, '')}\n".encode("utf-8"))
    return digest.hexdigest()


def unit_members(files: list[str], units: list[str]) -> dict[str, list[str]]:
    """Return {unit: [files owned by the unit]}. A file belongs to its deepest unit."""
    members: dict[str, list[str]] = defaultdict(list)
    for path in files:
        members[routing.unit_for_file(path, units)].append(path)
    return members


def source_hashes(repo: str) -> dict[str, str]:
    """Return {unit: source hash} for the current tracked files. Cheap: one git call."""
    blobs = git_blobs(repo)
    files = sorted(blobs)
    units = routing.find_units(files)
    members = unit_members(files, units)
    return {unit: source_hash(members.get(unit, []), blobs) for unit in units}


def trim(text: str, limit: int) -> str:
    """Cut text to at most limit characters, at a word boundary when possible."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut and text[limit] != " ":
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.")


def manifest_info(repo: str, unit: str) -> tuple[str, str]:
    """Return (name, description) from package.json, Cargo.toml or pyproject.toml of the unit."""
    base = Path(repo) / unit
    name = description = ""
    try:
        data = json.loads(routing._read(repo, f"{unit}/package.json") or "{}")
        if isinstance(data, dict):
            name = str(data.get("name") or "")
            description = str(data.get("description") or "")
    except ValueError:
        pass
    for file_name, table in (("Cargo.toml", "package"), ("pyproject.toml", "project")):
        if name and description:
            break
        try:
            data = tomllib.loads((base / file_name).read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        section = data.get(table, {})
        if isinstance(section, dict):
            name = name or str(section.get("name") or "")
            description = description or str(section.get("description") or "")
    return name, description


def first_paragraph(text: str, limit: int = MAX_README_CHARS) -> str:
    """Return the first text paragraph of a README, without headings, badges and markup."""
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    for block in re.split(r"\n\s*\n", text):
        lines = []
        for line in block.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "![", "[![", "<", "```", "---", "===", "|")):
                continue
            lines.append(_LINK_RE.sub(r"\1", line))
        paragraph = trim(" ".join(lines), limit)
        if len(paragraph) >= 10:
            return paragraph
    return ""


def readme_paragraph(repo: str, unit: str, unit_files: list[str]) -> str:
    """First paragraph of the README that is directly inside the unit."""
    names = sorted(f for f in unit_files
                   if str(PurePosixPath(f).parent) == unit and PurePosixPath(f).name.lower().startswith("readme"))
    return first_paragraph(routing._read(repo, names[0])) if names else ""


def _joined(items: list[str], budget: int) -> str:
    """Join items with commas, and stop before the budget is full."""
    out: list[str] = []
    used = 0
    for item in items:
        if used + len(item) + 2 > budget:
            break
        out.append(item)
        used += len(item) + 2
    return ", ".join(out)


def symbol_phrases(names: list[str]) -> list[str]:
    """Return at most MAX_SYMBOLS symbols as word phrases, most typical vocabulary first."""
    phrases = {" ".join(routing.tokens(name)) for name in names}
    phrases.discard("")
    frequency: Counter = Counter(word for phrase in phrases for word in phrase.split())

    def typical(phrase: str) -> tuple[float, str]:
        words = phrase.split()
        return (-sum(frequency[w] for w in words) / len(words), phrase)

    return sorted(phrases, key=typical)[:MAX_SYMBOLS]


def _names(paths: list[str]) -> list[str]:
    """Unique file stems as words, in a stable order: shallow files first, then by name."""
    seen: dict[str, None] = {}
    for path in sorted(paths, key=lambda p: (p.count("/"), p)):
        words = " ".join(routing.tokens(PurePosixPath(path).stem))
        if words:
            seen.setdefault(words)
    return list(seen)


def summarize_unit(repo: str, unit: str, unit_files: list[str], symbols: list[str],
                   imports: list[str], imported_by: list[str]) -> str:
    """Build the summary text of one unit."""
    own = [f for f in unit_files if not _TEST_RE.search(f.lower())]
    tests = [f for f in unit_files if _TEST_RE.search(f.lower())]
    name, description = manifest_info(repo, unit)
    prefix = unit + "/"
    folders = sorted({f[len(prefix):].split("/")[0] for f in own if "/" in f[len(prefix):]})
    manifest = ". ".join(part for part in (name, trim(description, 200)) if part)
    parts = [
        ("unit", f"unit {unit}"),
        ("manifest", manifest),
        ("readme", readme_paragraph(repo, unit, unit_files)),
        ("symbols", "symbols " + _joined(symbol_phrases(symbols), BUDGET["symbols"]) if symbols else ""),
        ("files", "files " + _joined(folders + _names(own), BUDGET["files"]) if own else ""),
        ("imports", "imports " + _joined(imports[:MAX_LISTED_UNITS], BUDGET["imports"]) if imports else ""),
        ("imported_by", "imported by " + _joined(imported_by[:MAX_LISTED_UNITS], BUDGET["imported_by"])
         if imported_by else ""),
        ("tests", "tests " + _joined(_names(tests), BUDGET["tests"]) if tests else ""),
    ]
    text = ". ".join(trim(value, BUDGET.get(key, MAX_SUMMARY_CHARS)) for key, value in parts if value)
    return trim(text, MAX_SUMMARY_CHARS)


def summarize_repo(repo: str) -> dict:
    """Summarize every routing unit of a repo.

    Returns {"commit_sha", "units": [{"rel_path", "summary", "source_hash"}], "edges": [(src, dst)]}.
    """
    repo = str(Path(repo).resolve())
    blobs = git_blobs(repo)
    files = routing.tracked_files(repo)
    units = routing.find_units(files)
    members = unit_members(files, units)
    by_unit: dict[str, list[str]] = defaultdict(list)
    for symbol, definitions in routing.symbols_by_unit(repo, files, units).items():
        for unit, _ in definitions:
            by_unit[unit].append(symbol)
    edges = routing.import_edges(repo, files, units)
    unit_set = set(units)
    imports: dict[str, Counter] = defaultdict(Counter)
    imported_by: dict[str, Counter] = defaultdict(Counter)
    for (src, dst), count in edges.items():
        if src in unit_set and dst in unit_set:
            imports[src][dst] += count
            imported_by[dst][src] += count

    def ranked(counter: Counter) -> list[str]:
        return [unit for unit, _ in sorted(counter.items(), key=lambda item: (-item[1], item[0]))]

    out = []
    for unit in units:
        unit_files = sorted(members.get(unit, []))
        out.append({
            "rel_path": unit,
            "summary": summarize_unit(repo, unit, unit_files, sorted(set(by_unit.get(unit, []))),
                                      ranked(imports[unit]), ranked(imported_by[unit])),
            "source_hash": source_hash(unit_files, blobs),
        })
    return {"commit_sha": head_sha(repo), "units": out,
            "edges": sorted(pair for pair in edges if pair[0] in unit_set and pair[1] in unit_set)}
