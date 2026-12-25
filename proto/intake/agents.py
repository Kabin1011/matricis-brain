"""Select the agent for each step, and use the next agent when one has no quota. Standard library only.

The owner sets the agents of a step in order, for example "look": ["sonnet", "codex"]. The first agent that has
quota and answers does the step. When no agent has quota, `NoQuota` tells the time when the first one has it again.
The results of the finished steps stay in the store until the task goes on, so no step runs two times.

The step "task" is different: `turn` does it in one session of Claude Code, from the plan to the end of the build.
The first turn selects the model. A different model would read all the code again, so the session does not change it.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import subprocess
import time
import uuid
from pathlib import Path

import claude_cli
import codex_cli
from claude_cli import ClaudeError, LimitError
from store import Store

CLAUDE = ("opus", "sonnet", "haiku")
STEPS = {
    "intake": ("sonnet", "codex"),
    "english": ("sonnet", "haiku", "codex"),
    "task": ("opus",),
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
OLD_STEPS = ("research", "plan", "review", "build", "verify", "browser", "report")  # In an old bot.json. They have no effect.
LEAST_USD = 0.05  # With less than this, a turn cannot do useful work.
UNKNOWN_SECONDS = 3600  # Wait for a limit that has no time.


class NoQuota(ClaudeError):
    """No agent of the step has quota. `until` is the time when the first one has it again."""

    def __init__(self, step: str, until: float):
        super().__init__(f"No agent has quota for the step {step}.")
        self.step, self.until = step, until


class NoBudget(NoQuota):
    """The session of a task reached its limit of cost. Only the owner can permit more."""

    def __init__(self, spent: float, until: float):
        super().__init__("task", until)
        self.args, self.spent = ("The session of the task reached its limit of cost.",), spent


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

    def __call__(self, system: str, text: str, pictures: list[bytes], schema: dict, *, step: str,
                 folder: Path | None = None, timeout: int = 900, reach=None):
        """Do one step."""
        parts = [step, system, text, json.dumps(schema), str(folder or "")]
        key = hashlib.sha256("\0".join(parts).encode() + b"\0".join(pictures)).hexdigest()
        if self.scope and (kept := self.store.result(self.scope, key)):
            return kept[0], kept[1]
        times, problem = [], None
        for name in self.steps[step]:
            if until := self.free_at(name):
                times.append(until)
                continue
            try:
                result, stats = self._run(name, system, text, pictures, schema, folder=folder, timeout=timeout,
                                          **({"reach": reach} if reach else {}))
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
        self._problem = NoQuota(step, min(times)) if times else problem or ClaudeError(
            f"The step {step} has no agent that can do it.")
        raise self._problem

    def turn(self, state: dict, system: str, text: str, pictures: list[bytes], schema: dict, *, limit: float,
             folder: Path, write: bool = False, unread: tuple = (), timeout: int = 1800) -> tuple[dict, dict]:
        """Do one turn of the session of a task. `state` is the session, and this function changes it.

        "spent" is the cost of the task, "until" is the cost at which it must stop. "seen" is the last cost that Claude
        Code gave for the present session.
        """
        names = [state["agent"]] if state.get("agent") else [name for name in self.steps["task"] if name in CLAUDE]
        free = [name for name in names if not self.free_at(name)]
        before = state.setdefault("spent", 0.0)
        left = state.setdefault("until", limit) - before
        if not free:
            self._problem = NoQuota("task", min(map(self.free_at, names)))
            raise self._problem
        if left < LEAST_USD:
            self._problem = NoBudget(before, self._clock())
            raise self._problem
        resume = bool(state.get("id"))
        turn = claude_cli.Turn(state.get("id") or str(uuid.uuid4()), resume, left, tuple(unread))

        def add(cost: float) -> None:
            """Claude Code gives the cost of all turns of the session. After a crash, it starts again at zero."""
            seen = state.get("seen", 0.0) if resume else 0.0
            state.update(spent=before + (cost - seen if cost >= seen else cost), seen=cost or seen)
        try:
            result, stats = self._run(free[0], system, text, pictures, schema, folder=folder, write=write, timeout=timeout, turn=turn)
        except ClaudeError as error:
            add(error.cost_usd)
            # After a timeout, the session exists, but nobody knows its cost.
            if error.cost_usd or isinstance(error.__cause__, subprocess.TimeoutExpired):
                state.update(id=turn.session, agent=free[0])
            self._problem = error
            if isinstance(error, LimitError):
                self._set_limit(free[0], error)
                self._problem = NoQuota("task", self.free_at(free[0]))
            elif isinstance(error, claude_cli.BudgetError):
                self._problem = NoBudget(state["spent"], self._clock())
            raise self._problem from (None if self._problem is error else error)
        add(stats["cost_usd"])
        state.update(id=turn.session, agent=free[0])
        # A turn that stopped has no statistics of its own. The next good turn has its cost.
        told, state["told"] = state.get("told", 0.0), state["spent"]
        return result, dict(stats, agent=free[0], cost_usd=state["spent"] - told)
