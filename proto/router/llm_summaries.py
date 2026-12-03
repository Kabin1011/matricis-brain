"""Behaviour descriptions of routing units, written once by a small LLM. Standard library only.

For each unit, this module builds a compact input and asks the local `claude -p` command for 2 to 4
plain sentences. The text says what the unit does for a user and which behaviour it implements.
The result goes to a JSONL cache. The cache key is (repo id, unit, source hash).
A unit with the same source hash makes no new call.

Usage:
  python proto/router/llm_summaries.py --cache <jsonl> [--workers 4] [--timeout 180] [--dry-run] <repo paths...>

The input of a call holds file content. The cache holds the answer text. Keep the cache in
%USERPROFILE%\\.matricis. Never put it in a repository.
The output of this tool has counts only. It never prints file content, paths or repo names.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import index  # noqa: E402
import summarize  # noqa: E402  (sets sys.path for matricis_w0)
from matricis_w0 import routing  # noqa: E402

MODEL = "claude-haiku-5-5"
PROMPT_VERSION = 1
MAX_INPUT_CHARS = 6000       # Cap of the built input, not counting the fixed instruction.
MAX_FILES = 4                # Most files with an excerpt.
EXCERPT_LINES = 60
MAX_LINE_CHARS = 200
MAX_FILE_LIST_CHARS = 700
MAX_OUTPUT_CHARS = 700       # Cap of the stored answer.
DEFAULT_WORKERS = 4
DEFAULT_TIMEOUT = 180        # Seconds for one call.
DEFAULT_RETRIES = 2          # Extra attempts after a failed call.

# File names that often hold the main behaviour of a unit. They go first.
ENTRY_STEMS = frozenset("""index main app server service services controller controllers router routes
handler handlers api view views page store""".split())
_TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|[._-](test|spec)\.|(^|/)test_|_test\.")
_SECRET_RE = re.compile(r"secret|credential|password|private[-_]?key|\.env|\.pem$|\.key$", re.I)
_MINIFIED_RE = re.compile(r"\.min\.|\.bundle\.|\.generated\.|\.g\.dart$|\.designer\.cs$", re.I)

INSTRUCTION = (
    "You describe one software unit (a folder of a code repository) so that a search tool can find it.\n"
    "Write 2 to 4 plain sentences. Say what the unit does for a user and which behaviour it implements.\n"
    "Use the words a person would use to ask about this behaviour. Do not repeat file names.\n"
    "Do not use markdown, lists or quotes. Give only the sentences.\n\n"
)


class LlmError(RuntimeError):
    """The LLM command failed. The message holds the exact error text."""


def cache_key(repo_id: str, unit: str, source_hash: str) -> tuple[str, str, str]:
    """Return the cache key of one unit."""
    return (repo_id, unit, source_hash)


def load_cache(path: str | os.PathLike) -> dict[tuple[str, str, str], str]:
    """Read the JSONL cache. A later record replaces an earlier one. A bad line is skipped."""
    cache: dict[tuple[str, str, str], str] = {}
    try:
        handle = open(path, encoding="utf-8")
    except FileNotFoundError:
        return cache
    with handle:
        for line in handle:
            try:
                record = json.loads(line)
                if record.get("prompt_version") != PROMPT_VERSION or not record.get("text"):
                    continue
                cache[cache_key(record["repo_id"], record["unit"], record["source_hash"])] = record["text"]
            except (ValueError, KeyError, AttributeError):
                continue
    return cache


def append_cache(path: str | os.PathLike, record: dict) -> None:
    """Add one record to the end of the cache file."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def select_files(repo: str, unit_files: list[str], limit: int = MAX_FILES) -> list[str]:
    """Pick the files that show the behaviour of a unit: entry names first, then the largest."""
    ranked = []
    for path in unit_files:
        lower = path.lower()
        pure = PurePosixPath(lower)
        if (pure.suffix not in routing.SOURCE_EXT or _TEST_RE.search(lower) or _SECRET_RE.search(lower)
                or _MINIFIED_RE.search(lower)):
            continue
        try:
            size = os.path.getsize(os.path.join(repo, path))
        except OSError:
            continue
        if size == 0 or size > routing.MAX_FILE_BYTES:
            continue
        ranked.append((0 if pure.stem in ENTRY_STEMS else 1, -size, path))
    return [path for _, _, path in sorted(ranked)[:limit]]


def excerpt(repo: str, path: str, max_chars: int) -> str:
    """Return the first lines of a file, cut to max_chars."""
    lines = routing._read(repo, path).splitlines()[:EXCERPT_LINES]
    text = "\n".join(line[:MAX_LINE_CHARS].rstrip() for line in lines)
    return text[:max_chars]


def build_input(repo: str, unit: str, summary: str, unit_files: list[str]) -> str:
    """Build the input text of one unit. The length is at most MAX_INPUT_CHARS."""
    file_list = ", ".join(PurePosixPath(f).name for f in sorted(unit_files))
    if len(file_list) > MAX_FILE_LIST_CHARS:
        file_list = file_list[:MAX_FILE_LIST_CHARS].rsplit(",", 1)[0] + ", ..."
    head = f"Unit path: {unit}\nSummary: {summary}\nFiles ({len(unit_files)}): {file_list}\n"
    chosen = select_files(repo, unit_files)
    parts = [head]
    remaining = MAX_INPUT_CHARS - len(head)
    for position, path in enumerate(chosen):
        title = f"\n--- excerpt of {PurePosixPath(path).name}\n"
        share = (remaining - len(title) * (len(chosen) - position)) // (len(chosen) - position)
        if share <= 0:
            break
        body = excerpt(repo, path, share)
        if not body.strip():
            continue
        parts.append(title + body + "\n")
        remaining -= len(title) + len(body) + 1
    return "".join(parts)[:MAX_INPUT_CHARS]


def build_prompt(input_text: str) -> str:
    return INSTRUCTION + input_text


def clean_answer(text: str) -> str:
    """Make the answer one plain paragraph of at most MAX_OUTPUT_CHARS characters."""
    text = re.sub(r"[`*#>]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return summarize.trim(text, MAX_OUTPUT_CHARS)


def call_claude(prompt: str, timeout: int = DEFAULT_TIMEOUT, model: str = MODEL) -> str:
    """Run `claude -p` once. The prompt goes in on stdin. Raise LlmError with the exact error text."""
    exe = shutil.which("claude")
    if not exe:
        raise LlmError("claude command not found")
    command = [exe, "-p", "--model", model, "--no-session-persistence", "--disable-slash-commands",
               "--tools", "", "--"]
    # A neutral working folder keeps project instructions out of the call.
    with tempfile.TemporaryDirectory() as cwd:
        try:
            proc = subprocess.run(command, input=prompt.encode("utf-8"), capture_output=True,
                                  timeout=timeout, cwd=cwd)
        except subprocess.TimeoutExpired as error:
            raise LlmError(f"timeout after {timeout} s") from error
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or not out:
        raise LlmError(f"exit {proc.returncode}: {(err or out)[:500]}")
    return out


def describe(prompt: str, call=call_claude, retries: int = DEFAULT_RETRIES, timeout: int = DEFAULT_TIMEOUT,
             delay: float = 2.0) -> tuple[str, int]:
    """Call the LLM with retries. Return (clean answer, number of calls made)."""
    calls = 0
    for attempt in range(retries + 1):
        calls += 1
        try:
            answer = clean_answer(call(prompt, timeout))
            if answer:
                return answer, calls
            error = LlmError("empty answer")
        except LlmError as caught:
            error = caught
        if attempt == retries:
            error.calls = calls  # type: ignore[attr-defined]
            raise error
        time.sleep(delay * (attempt + 1))
    raise LlmError("unreachable")


def collect_units(repo: str) -> tuple[str, list[dict]]:
    """Return (repo_id, units). Each unit has rel_path, summary, source_hash and files."""
    repo = os.path.abspath(repo)
    result = summarize.summarize_repo(repo)
    files = routing.tracked_files(repo)
    members = summarize.unit_members(files, routing.find_units(files))
    units = [{**unit, "files": sorted(members.get(unit["rel_path"], []))} for unit in result["units"]]
    return index.repo_id_for(repo), units


def ensure_summaries(repos: list[str], cache_path: str, call=call_claude, workers: int = DEFAULT_WORKERS,
                     timeout: int = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES, delay: float = 2.0,
                     dry_run: bool = False) -> dict:
    """Make sure the cache holds a text for each unit. Call the LLM only for missing units.

    Returns counts: units, cached, calls (all attempts), generated, failed, input_chars, output_chars, seconds.
    Raises LlmError after the first unit that fails all attempts. Finished units stay in the cache.
    """
    started = time.perf_counter()
    cache = load_cache(cache_path)
    stats = {"units": 0, "cached": 0, "calls": 0, "generated": 0, "failed": 0, "input_chars": 0,
             "output_chars": 0, "seconds": 0.0}
    jobs = []
    for repo in repos:
        repo = os.path.abspath(repo)
        repo_id, units = collect_units(repo)
        for unit in units:
            stats["units"] += 1
            key = cache_key(repo_id, unit["rel_path"], unit["source_hash"])
            if key in cache:
                stats["cached"] += 1
                continue
            text = build_input(repo, unit["rel_path"], unit["summary"], unit["files"])
            jobs.append((key, text))
    if dry_run:
        stats["input_chars"] = sum(len(text) for _, text in jobs)
        stats["pending"] = len(jobs)
        stats["seconds"] = time.perf_counter() - started
        return stats

    stop = threading.Event()
    first_error: list[LlmError] = []

    def work(key, text):
        if stop.is_set():
            return key, text, None, 0
        try:
            answer, calls = describe(build_prompt(text), call, retries, timeout, delay)
            return key, text, answer, calls
        except LlmError as error:
            stop.set()
            if not first_error:
                first_error.append(error)
            return key, text, None, getattr(error, "calls", 1)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(work, key, text) for key, text in jobs]
        for future in as_completed(futures):
            key, text, answer, calls = future.result()
            stats["calls"] += calls
            if calls:
                stats["input_chars"] += len(text) * calls
            if answer is None:
                stats["failed"] += int(calls > 0)
                continue
            stats["generated"] += 1
            stats["output_chars"] += len(answer)
            cache[key] = answer
            append_cache(cache_path, {"repo_id": key[0], "unit": key[1], "source_hash": key[2],
                                      "prompt_version": PROMPT_VERSION, "model": MODEL, "text": answer,
                                      "input_chars": len(text)})
    stats["seconds"] = time.perf_counter() - started
    if first_error:
        error = first_error[0]
        error.stats = stats  # type: ignore[attr-defined]
        raise error
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cache", required=True, help="JSONL cache file (keep it outside the repository)")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES)
    parser.add_argument("--dry-run", action="store_true", help="count the missing units, make no call")
    parser.add_argument("repos", nargs="+")
    args = parser.parse_args(argv)
    workers = min(args.workers, DEFAULT_WORKERS)
    try:
        stats = ensure_summaries(args.repos, args.cache, workers=workers, timeout=args.timeout,
                                 retries=args.retries, dry_run=args.dry_run)
    except LlmError as error:
        stats = getattr(error, "stats", {})
        print(f"LLM error: {error}", file=sys.stderr)
        print(f"stats: {json.dumps(stats, sort_keys=True)}", file=sys.stderr)
        return 2
    print(f"model={MODEL} prompt_version={PROMPT_VERSION}")
    print(f"units={stats['units']} cached={stats['cached']} calls={stats['calls']} "
          f"generated={stats['generated']} failed={stats['failed']}")
    print(f"input chars sent={stats['input_chars']} (about {stats['input_chars'] // 4} tokens, "
          f"without the fixed instruction) output chars={stats['output_chars']}")
    if args.dry_run:
        print(f"dry run: {stats['pending']} units need a call")
    print(f"time: {stats['seconds']:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
