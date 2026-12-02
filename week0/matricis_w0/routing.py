"""Routing units, draft routing questions, and the baseline router.

Unit rule (spec, section 3): a folder is a routing unit if it contains a manifest
file, or if it is at depth 1 or 2 and contains at least 3 tracked source files.
Only files tracked by git are used, so .gitignore is respected.

Draft questions:
- DIRECT: "Where is <symbol> implemented?" The ground truth is computed: the unit
  that holds the only definition of the symbol. These questions are easy for
  lexical search, because the symbol name is in the question. Rewrite some of
  them without the symbol name before approval.
- DEPENDENCY: "Which parts are affected if I change <unit>?" The ground truth is
  the units that import it (relative imports in JS/TS, package imports in Python).
- INDIRECT and CROSS_REPO: rows with an empty question. the owner writes them,
  because they need knowledge that the code does not show.

Baseline router: BM25 over the tracked file paths of each unit (spec, 4.5).
MVP-1 must beat it by at least 10 points of recall@5.
"""
from __future__ import annotations

import csv
import math
import os
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

from .common import data_dir, norm_path

MANIFESTS = {"Cargo.toml", "package.json", "pyproject.toml", "go.mod", "setup.py"}
SOURCE_EXT = {".rs", ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".cs", ".java",
              ".kt", ".swift", ".dart", ".vue", ".svelte", ".rb", ".php", ".c", ".cc", ".cpp", ".h", ".hpp"}
SYMBOL_RE = {
    ".py": re.compile(r"^(?:class|def|async def)\s+([A-Za-z_]\w{5,})", re.M),
    ".rs": re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_]\w{5,})", re.M),
    ".go": re.compile(r"^(?:func(?:\s*\([^)]*\))?|type)\s+([A-Za-z_]\w{5,})", re.M),
    ".cs": re.compile(r"\b(?:class|interface|record|struct)\s+([A-Za-z_]\w{5,})"),
    "js": re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\*?|class)\s+([A-Za-z_$][\w$]{5,})"
                     r"|^\s*export\s+const\s+([A-Za-z_$][\w$]{5,})\s*=", re.M),
}
JS_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}
JS_IMPORT_RE = re.compile(r"""(?:from\s+|require\(\s*|import\(\s*|import\s+)['"]((?:\.{1,2}|@|~)/[^'"]+)['"]""")
PY_IMPORT_RE = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))", re.M)
GENERIC = {"constructor", "default", "render", "handler", "index", "props", "styles", "config", "setup",
           "main", "build", "create", "update", "delete", "values", "toString", "__init__"}
MAX_FILE_BYTES = 300_000
QUESTION_FIELDS = ["id", "repo", "question", "correct_subfolders", "category", "status", "hint"]


def tracked_files(repo: str) -> list[str]:
    proc = subprocess.run(["git", "-C", repo, "ls-files", "-z"], capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise SystemExit(f"git ls-files failed in {repo}: {proc.stderr.decode(errors='replace').strip()}")
    return [item for item in proc.stdout.decode("utf-8", errors="replace").split("\0") if item]


def find_units(files: list[str]) -> list[str]:
    manifest_dirs = {str(PurePosixPath(f).parent) for f in files if PurePosixPath(f).name in MANIFESTS
                     or f.endswith(".csproj")}
    source_count: Counter = Counter()
    for f in files:
        if PurePosixPath(f).suffix.lower() not in SOURCE_EXT:
            continue
        parts = PurePosixPath(f).parts[:-1]
        for depth in (1, 2):
            if len(parts) >= depth:
                source_count["/".join(parts[:depth])] += 1
    units = {d for d in manifest_dirs if d != "."} | {d for d, n in source_count.items() if n >= 3}
    return sorted(units)


def unit_for_file(path: str, units: list[str]) -> str:
    """The deepest unit that contains the file, or '.' for the repo root."""
    best = "."
    for unit in units:
        if path.startswith(unit + "/") and len(unit) > len(best if best != "." else ""):
            best = unit
    return best


def _read(repo: str, rel: str) -> str:
    full = os.path.join(repo, rel)
    try:
        if os.path.getsize(full) > MAX_FILE_BYTES:
            return ""
        with open(full, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def symbols_by_unit(repo: str, files: list[str], units: list[str]) -> dict[str, list[tuple[str, str]]]:
    """Return {symbol: [(unit, file)]} for each definition found."""
    found: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for rel in files:
        ext = PurePosixPath(rel).suffix.lower()
        regex = SYMBOL_RE.get("js" if ext in JS_EXT else ext)
        if not regex or "test" in rel.lower() or "/vendor/" in rel or "node_modules" in rel:
            continue
        for match in regex.finditer(_read(repo, rel)):
            name = next(group for group in match.groups() if group)
            if name not in GENERIC:
                found[name].append((unit_for_file(rel, units), rel))
    return found


def import_edges(repo: str, files: list[str], units: list[str]) -> Counter:
    """Return Counter{(importer_unit, imported_unit): count}."""
    edges: Counter = Counter()
    file_set = set(files)
    py_modules = {}
    for rel in files:
        if rel.endswith(".py"):
            module = rel[:-3].replace("/", ".")
            if module.endswith(".__init__"):
                module = module[: -len(".__init__")]
            py_modules[module] = rel
    for rel in files:
        ext = PurePosixPath(rel).suffix.lower()
        src_unit = unit_for_file(rel, units)
        targets = []
        if ext in JS_EXT:
            base = PurePosixPath(rel).parent
            for spec in JS_IMPORT_RE.findall(_read(repo, rel)):
                if spec[0] in "@~":  # Common alias: "@/x" or "~/x" means "<package root>/src/x".
                    root = next((u for u in units if rel.startswith(u + "/src/")), "")
                    spec_path = PurePosixPath(root) / "src" / spec[2:] if root else PurePosixPath("src") / spec[2:]
                    target = os.path.normpath(str(spec_path)).replace("\\", "/")
                else:
                    target = os.path.normpath(str(base / spec)).replace("\\", "/")
                for candidate in [target] + [target + e for e in (".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js")]:
                    if candidate in file_set:
                        targets.append(candidate)
                        break
        elif ext == ".py":
            for a, b in PY_IMPORT_RE.findall(_read(repo, rel)):
                module = a or b
                for key in (module, module.rsplit(".", 1)[0]):
                    if key in py_modules:
                        targets.append(py_modules[key])
                        break
        for target in targets:
            dst_unit = unit_for_file(target, units)
            if dst_unit != src_unit and dst_unit != ".":
                edges[(src_unit, dst_unit)] += 1
    return edges


def draft(repos: list[str], direct_n: int = 10, dependency_n: int = 6, indirect_n: int = 8, cross_n: int = 6) -> Path:
    out_dir = data_dir()
    questions: list[dict] = []
    unit_rows = []
    per_repo = max(1, len(repos))
    for repo in repos:
        repo = norm_path(os.path.abspath(repo))
        name = PurePosixPath(repo).name
        files = tracked_files(repo)
        units = find_units(files)
        unit_files = Counter(unit_for_file(f, units) for f in files)
        for unit in units:
            unit_rows.append({"repo": name, "unit": unit, "tracked_files": unit_files.get(unit, 0)})
        symbols = symbols_by_unit(repo, files, units)
        unique = [(sym, defs[0]) for sym, defs in symbols.items() if len(defs) == 1 and defs[0][0] != "."]
        used_units: set[str] = set()
        picked = []
        for sym, (unit, rel) in sorted(unique, key=lambda item: (-len(item[0]), item[0])):
            if unit in used_units:
                continue
            used_units.add(unit)
            picked.append((sym, unit, rel))
            if len(picked) >= max(1, direct_n // per_repo):
                break
        for sym, unit, rel in picked:
            questions.append({"repo": name, "question": f"Where is {sym} implemented?",
                              "correct_subfolders": unit, "category": "DIRECT", "status": "DRAFT",
                              "hint": f"defined in {rel}; rewrite without the symbol name for a harder test"})
        importers: dict[str, Counter] = defaultdict(Counter)
        for (src, dst), count in import_edges(repo, files, units).items():
            importers[dst][src] += count
        ranked = sorted(importers.items(), key=lambda item: -sum(item[1].values()))
        for dst, sources in ranked[: max(1, dependency_n // per_repo)]:
            top = [unit for unit, _ in sources.most_common(2)]
            questions.append({"repo": name, "question": f"Which parts are affected if I change {dst}?",
                              "correct_subfolders": ";".join(top), "category": "DEPENDENCY", "status": "DRAFT",
                              "hint": f"importers: {', '.join(f'{u}({c})' for u, c in sources.most_common(5))}"})
    for _ in range(indirect_n):
        questions.append({"repo": "", "question": "", "correct_subfolders": "", "category": "INDIRECT",
                          "status": "TODO_OWNER", "hint": "Where do I change <behaviour>? Folder name must not contain the words."})
    for _ in range(cross_n if len(repos) > 1 else 0):
        questions.append({"repo": "", "question": "", "correct_subfolders": "", "category": "CROSS_REPO",
                          "status": "TODO_OWNER", "hint": "Use repo/unit in correct_subfolders."})
    for index, row in enumerate(questions, start=1):
        row["id"] = f"Q{index:02d}"
    path = out_dir / "routing-questions.draft.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=QUESTION_FIELDS)
        writer.writeheader()
        writer.writerows(questions)
    with open(out_dir / "routing-units.csv", "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["repo", "unit", "tracked_files"])
        writer.writeheader()
        writer.writerows(unit_rows)
    return path


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def tokens(text: str) -> list[str]:
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return [token for token in _TOKEN_RE.findall(spaced.lower()) if len(token) > 1]


class BM25:
    def __init__(self, docs: dict[str, list[str]], k1: float = 1.2, b: float = 0.75):
        self.docs = {key: Counter(value) for key, value in docs.items()}
        self.lengths = {key: sum(value.values()) for key, value in self.docs.items()}
        self.avg = sum(self.lengths.values()) / max(1, len(self.lengths))
        df: Counter = Counter()
        for counter in self.docs.values():
            df.update(counter.keys())
        n = len(self.docs)
        self.idf = {term: math.log(1 + (n - freq + 0.5) / (freq + 0.5)) for term, freq in df.items()}
        self.k1, self.b = k1, b

    def search(self, query: str, k: int) -> list[tuple[str, float]]:
        terms = tokens(query)
        scores = []
        for key, counter in self.docs.items():
            score = 0.0
            for term in terms:
                tf = counter.get(term, 0)
                if tf:
                    norm = tf + self.k1 * (1 - self.b + self.b * self.lengths[key] / self.avg)
                    score += self.idf.get(term, 0) * tf * (self.k1 + 1) / norm
            if score > 0:
                scores.append((key, score))
        scores.sort(key=lambda item: -item[1])
        return scores[:k]


def evaluate(questions_csv: str, repos: list[str], k: int = 5) -> str:
    """Recall@1 and recall@k of the path-only BM25 router on APPROVED questions."""
    docs: dict[str, list[str]] = {}
    for repo in repos:
        repo = norm_path(os.path.abspath(repo))
        name = PurePosixPath(repo).name
        files = tracked_files(repo)
        units = find_units(files)
        for f in files:
            unit = unit_for_file(f, units)
            docs.setdefault(f"{name}/{unit}", []).extend(tokens(f))
    router = BM25(docs)
    with open(questions_csv, encoding="utf-8-sig", newline="") as handle:
        rows = [row for row in csv.DictReader(handle)
                if row.get("question") and (row.get("status", "APPROVED").upper() == "APPROVED")]
    if not rows:
        return "No APPROVED questions. Set status=APPROVED on reviewed rows first."
    repo_names = {PurePosixPath(norm_path(os.path.abspath(r))).name for r in repos}
    hit1 = hitk = 0
    by_cat: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for row in rows:
        truth = set()
        for item in row["correct_subfolders"].split(";"):
            item = item.strip().strip("/")
            if not item:
                continue
            truth.add(item if item.split("/")[0] in repo_names and item != row["repo"] else f"{row['repo']}/{item}")
        result = [key for key, _ in router.search(row["question"], k)]
        h1 = int(bool(result) and result[0] in truth)
        hk = int(bool(truth & set(result)))
        hit1 += h1
        hitk += hk
        by_cat[row.get("category", "?")][0] += hk
        by_cat[row.get("category", "?")][1] += 1
    lines = [f"Baseline router (BM25 over file paths), {len(rows)} approved questions:",
             f"recall@1 = {hit1 / len(rows):.2f}", f"recall@{k} = {hitk / len(rows):.2f}"]
    lines += [f"  {cat}: recall@{k} = {h / n:.2f} (n={n})" for cat, (h, n) in sorted(by_cat.items())]
    return "\n".join(lines)
