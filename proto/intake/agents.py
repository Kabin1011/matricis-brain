"""Select the agent for each step, and use the next agent when one has no quota. Standard library only.

The owner sets the agents of a step in order, for example "research": ["opus", "codex"]. The first agent that has
quota and answers does the step. When no agent has quota, `NoQuota` tells the time when the first one has it again.
The results of the finished steps stay in the store until the task goes on, so no step runs two times.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import time
from pathlib import Path

import claude_cli
import codex_cli
from claude_cli import ClaudeError, LimitError
from store import Store

CLAUDE = ("opus", "sonnet", "haiku")
STEPS = {
    "intake": ("sonnet", "codex"),
    "english": ("sonnet", "haiku", "codex"),
    "research": ("opus", "codex"),
    "plan": ("opus", "codex"),
    "review": ("opus", "codex"),
    "build": ("codex", "sonnet"),
    "verify": ("codex", "sonnet", "opus"),
    "browser": ("haiku", "sonnet", "codex"),
    "report": ("opus", "codex"),
    # Questions of the owner to Claude (talk.py, questions.py).
    "talk": ("haiku", "sonnet", "codex"),
    "look": ("sonnet", "opus", "codex"),
    "clarify": ("sonnet", "haiku", "codex"),
    "match": ("sonnet", "haiku", "codex"),
    # Errands. Codex cannot do them: its calls have no network and no connector.
    "web": ("sonnet", "opus"),
    "notion": ("haiku", "sonnet"),
    "write": ("haiku", "sonnet"),
}
UNKNOWN_SECONDS = 3600  # Wait for a limit that has no time.
HANDOVER = ("\n\nA different agent started this step and stopped. The folder can have a part of its changes. "
            "Examine them first, and then complete the step.")


class NoQuota(ClaudeError):
    """No agent of the step has quota. `until` is the time when the first one has it again."""

    def __init__(self, step: str, until: float):
        super().__init__(f"No agent has quota for the step {step}.")
        self.step, self.until = step, until


def known(name: str) -> bool:
    """True for a model of Claude, for "codex", and for "codex:<model>"."""
    return name in CLAUDE or re.fullmatch(r"codex(:[A-Za-z0-9._-]+)?", name) is not None


def run(name: str, system: str, text: str, pictures: list[bytes], schema: dict, **options) -> tuple[dict, dict]:
    if name in CLAUDE:
        return claude_cli.ask(system, text, pictures, schema, model=name, **options)
    if options.pop("reach", None):
        raise ClaudeError("Codex cannot use the web or Notion for the bot.")
    return codex_cli.ask(system, text, pictures, schema, model=name.partition(":")[2], **options)


class Agents:
    def __init__(self, store: Store, steps: dict | None = None, *, run=run, clock=time.time):
        self.store, self.steps = store, {**STEPS, **(steps or {})}
        self._run, self._clock = run, clock
        self.scope = ""  # Name of the work that the calls belong to. Without a name, the store keeps no result.
        self._problem: ClaudeError | None = None

    # Limits
    def _limits(self) -> dict:
        return json.loads(self.store.get("limits", "{}"))

    def free_at(self, name: str) -> float:
        """Return the time when the agent has quota again, or 0."""
        limits, group = self._limits(), "claude" if name in CLAUDE else "codex"
        until = max(limits.get(group, 0), limits.get(f"claude:{name}", 0))
        return until if until > self._clock() else 0

    def _set_limit(self, name: str, error: LimitError) -> None:
        now = self._clock()
        group = "codex" if name not in CLAUDE else f"claude:{error.family}" if error.family else "claude"
        limits = {key: until for key, until in self._limits().items() if until > now}
        limits[group] = error.until if error.until and error.until > now else now + UNKNOWN_SECONDS
        self.store.set("limits", json.dumps(limits))

    # Finished steps
    def has_results(self) -> bool:
        return bool(self.scope) and self.store.has_results(self.scope)

    @contextlib.contextmanager
    def work(self, scope: str):
        """Keep the result of each step in this block. When an agent fails, the owner can start the block again,
        and it continues after the last finished step. This also holds when the program stops."""
        self.scope = scope
        try:
            yield
            self.store.forget_results(scope)
        except Exception as error:
            if error is not self._problem:
                self.store.forget_results(scope)  # The fault is not in a call. An old result can be the cause.
            raise
        finally:
            self.scope = ""

    def once(self, name: str, make):
        """Return the value that `make` gave the first time in this work."""
        if self.scope and (kept := self.store.result(self.scope, name)):
            return kept
        value = make()
        if self.scope:
            self.store.keep_result(self.scope, name, value)
        return value

    def __call__(self, system: str, text: str, pictures: list[bytes], schema: dict, *, step: str,
                 folder: Path | None = None, write: bool = False, timeout: int = 900, not_by: tuple = (), reach=None):
        """Do one step. `not_by` names the agents that must not do it, for example the author of the code."""
        parts = [step, system, text, json.dumps(schema), str(folder or ""), *not_by]
        key = hashlib.sha256("\0".join(parts).encode() + b"\0".join(pictures)).hexdigest()
        if self.scope and (kept := self.store.result(self.scope, key)):
            return kept[0], kept[1]
        times, problem = [], None
        for name in self.steps[step]:
            if name in not_by:
                continue
            if until := self.free_at(name):
                times.append(until)
                continue
            try:
                result, stats = self._run(name, system, text, pictures, schema, folder=folder, write=write,
                                          timeout=timeout, **({"reach": reach} if reach else {}))
            except LimitError as error:
                self._set_limit(name, error)
                times.append(self.free_at(name))
            except ClaudeError as error:
                problem = error  # For example, the program is not installed.
            else:
                stats = dict(stats, agent=name)
                if self.scope:
                    self.store.keep_result(self.scope, key, [result, stats])
                return result, stats
            if write and HANDOVER not in text:
                text += HANDOVER
        self._problem = NoQuota(step, min(times)) if times else problem or ClaudeError(
            f"The step {step} has no agent that can do it.")
        raise self._problem
