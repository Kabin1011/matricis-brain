"""Stream one local provider turn. Only the UI gets the reply. Discard tool input and output."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import claude_cli
import codex_cli
import handoff
import verify

PROVIDERS = ("claude", "codex")
TIMEOUT = 24 * 3600  # A turn can wait for a permission while the owner is away. The owner can stop it at any time.
# The check has a shell to run tests, but it must not change the work.
CHECK_DENIED = ["Edit", "Write", "NotebookEdit", *verify.DENIED]
REVIEW = ("Independently check the current files against the task and the requested changes. "
          "Run the checks of the repository. "
          "Start your last message with a line that has only the word PASS, FAIL or UNCERTAIN. "
          "Use PASS only if you verified all requirements. Use FAIL if you found a fault. "
          "Use UNCERTAIN if you found no fault, but could not verify all requirements. "
          "Then give evidence and list any faults. Do not edit files.")
# A session has the tools of a normal session of Claude Code (D-062). The definitions of most tools load only on demand.
TOOLS = """You have the tools of a normal Claude Code session: a shell, the web, MCP servers, connectors and two browsers.
Load a tool only if the task needs it.
A test in a browser is not a standard step. Do it only if the task or the owner asks for it, and then do it yourself. If only
a browser can show a result, say this in your last message, and the owner decides.
- The server `browser` has an empty profile and reaches only this computer. Use it to test a product that you start here.
- Claude in Chrome is the browser of the owner, with the sign-ins of the owner. Use it for a page on the internet. Only look
  there, unless the owner asks for a change.
No tool here controls the Windows desktop. Stop the programs that you started."""
VERDICT = re.compile(r"^[\s*_#`]*(PASS|FAIL|UNCERTAIN)\b", re.M)


def check_result(turn, answer, state):
    """Read the verdict. The agent can write about its progress first, so the verdict is not always in the first line."""
    verdicts = set(VERDICT.findall(answer)) if state == "done" else set()
    good = bool(verdicts) and "FAIL" not in verdicts
    # An open item shows "found no fault, but did not confirm" in the app and in Telegram (D-057).
    items = [{"text": "The request as a whole", "result": "cannot tell", "proof": ""}] if good and "UNCERTAIN" in verdicts else []
    return {"manual": True, "session": str(turn), "at": time.time(), "items": items,
            "state": "error" if state != "done" else "passed" if good else "failed",
            "summary": answer if state == "done" else "The check did not finish. Run it again."}


@dataclass
class Options:
    """One turn of an agent of a task that has an orchestrator. `kind` is "lead", "work" or "review"."""

    provider: str
    kind: str
    write: bool
    thread: str  # The conversation that continues, or "".
    session: str  # The ID of a new conversation of Claude, or "".
    own: Path  # A folder for the settings.
    model: str = ""
    system: str = ""
    schema: dict | None = None


@dataclass
class Result:
    """`until` is the time when the quota is back: 0 if Claude did not say it, and None if the quota is not the cause."""

    ok: bool = False
    text: str = ""
    thread: str = ""
    data: dict | None = None
    cost: float = 0
    until: float | None = None
    why: str = "The program of the agent stopped."


def available() -> list[str]:
    names = []
    for name, find in zip(PROVIDERS, (claude_cli.find_claude, codex_cli.find_codex)):
        try:
            find()
            names.append(name)
        except claude_cli.ClaudeError:
            pass
    return names


def command(provider: str, write: bool, thread: str, review: bool, own: Path, session: str = "") -> list[str]:
    """Return the command for one turn. `own` is a folder for its settings. `session` is the ID of a new Claude thread."""
    for one in filter(None, (thread, session)):
        uuid.UUID(one)
    if provider == "codex":
        # Without its Windows sandbox, Codex refuses each command, also one that only reads a file.
        sandbox = ["-c", 'windows.sandbox="unelevated"'] if os.name == "nt" else []
        return [codex_cli.find_codex(), "exec", "--ignore-user-config", "--skip-git-repo-check",
                "--json", "-c", 'approval_policy="never"', *sandbox, "--sandbox", "workspace-write" if write else "read-only",
                *(["--ephemeral"] if review else []), *(["resume", thread] if thread else []), "-"]
    if provider != "claude":
        raise ValueError("Unknown provider.")
    # The session has the tools, the settings and the MCP servers of the owner (D-062). Plan mode protects the files before
    # the owner approves the plan.
    claude, settings = claude_cli.find_claude(), own / "settings.json"
    own.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(handoff.turn_settings(claude, not review)), encoding="utf-8")
    servers = verify.browser_file(own)
    return [claude, "-p", "--chrome", "--permission-mode", "auto" if write or review else "plan", "--settings", str(settings),
            *(["--mcp-config", str(servers)] if servers else []),
            # The folder of the task has the pictures and the files of the request, outside the repository.
            "--allowedTools", ",".join([handoff.read_rule(own.parent), *(["mcp__browser"] if servers else [])]),
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            *(["--no-session-persistence", "--max-budget-usd", str(verify.LIMIT_USD), "--disallowedTools", ",".join(CHECK_DENIED)]
              if review else []),
            *(["--resume", thread] if thread else ["--session-id", session] if session else [])]


class Reply:
    """Keep only assistant text, the thread ID and a short description of the current operation."""

    def __init__(self, thread=""):
        self.thread = thread
        self.text = self.partial = ""
        self.activity = "Waiting for the agent"
        self.complete = self.failed = False
        self.data, self.cost, self.until, self.why = None, 0.0, None, ""

    def read(self, event: dict):
        kind = event.get("type")
        if kind == "thread.started" or (kind == "system" and event.get("subtype") == "init"):
            self.thread = str(uuid.UUID(event.get("thread_id") or event.get("session_id")))
            self.activity = "Thinking"
        elif kind == "stream_event" and not event.get("parent_tool_use_id"):
            part = event["event"]
            if part.get("type") == "content_block_delta" and part["delta"].get("type") == "text_delta":
                self.partial += part["delta"]["text"]
                self.activity = "Writing a reply"
            elif part.get("content_block", {}).get("type") == "tool_use":
                self.activity = "Using a tool"
        elif kind == "assistant" and not event.get("parent_tool_use_id"):
            blocks = event["message"]["content"]
            words = "\n".join(b["text"] for b in blocks if b["type"] == "text")
            if words:
                self.text += words + "\n\n"
                self.partial = ""
            self.activity = "Using a tool" if any(b["type"] == "tool_use" for b in blocks) else "Writing a reply"
        elif kind in ("item.started", "item.completed"):
            item = event["item"]
            if item["type"] == "agent_message" and kind == "item.completed":
                self.text += item["text"] + "\n\n"
                self.activity = "Writing a reply"
            elif kind == "item.started":
                self.activity = {"command_execution": "Running a command", "file_change": "Editing files",
                                 "reasoning": "Thinking"}.get(item["type"], "Using a tool")
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            self.until = float(info.get("resetsAt") or 0) if info.get("status") == "rejected" else None
        elif kind == "result":
            self.data, self.cost = event.get("structured_output"), float(event.get("total_cost_usd") or 0)
            self.failed = bool(event.get("is_error")) or event.get("subtype") != "success"
            if self.failed:
                self.why = str(event.get("result") or event.get("subtype"))[:300]
                if self.until is None and claude_cli.says_limit(self.why):
                    self.until = 0.0
            if not self.failed and not self.text and event.get("result"):
                self.text, self.partial = event["result"], ""
            self.complete = not self.failed
        elif kind == "turn.completed":
            self.complete = True
        elif kind == "turn.failed":
            self.failed = True

    def answer(self):
        return (self.text + self.partial).strip()[:64000]


def turn(options: Options, folder: Path, text: str, update, cancel) -> Result:
    """Run one turn of an agent that has an orchestrator. A failure is a result too."""
    review, extra = options.kind == "review", []
    if options.provider == "claude":
        extra = ["--model", options.model]
        if options.system:
            extra += ["--append-system-prompt", f"{options.system}\n\n{TOOLS}"]
        else:
            text = f"{text}\n\n{TOOLS}" if not options.thread else text
        if options.schema:
            extra += ["--json-schema", json.dumps(options.schema)]
        if not review:  # The plan goes to the owner through the orchestrator, and not through a dialog of Claude Code.
            extra += ["--disallowedTools", "ExitPlanMode,EnterPlanMode"]
    args = command(options.provider, options.write, options.thread, review, options.own, options.session) + extra
    limit = verify.LIMIT_SECONDS if review else TIMEOUT
    start = time.monotonic()
    if options.provider == "claude" and not options.write and not review:
        # Before the approval, a change of a file is refused at once. It does not become a question for the owner.
        path = options.own / "settings.json"
        settings = json.loads(path.read_text(encoding="utf-8"))
        settings["permissions"]["deny"] = ["Edit(//**)"]
        path.write_text(json.dumps(settings), encoding="utf-8")
    reply, code = _stream(args, options.provider, folder, text, options.thread, limit, update, cancel)
    ok = not code and not reply.failed and reply.complete and bool(reply.answer() or reply.data)
    why = reply.why or (f"It did not end in {limit // 60} minutes." if time.monotonic() - start >= limit else Result.why)
    return Result(ok, reply.answer(), reply.thread, reply.data if isinstance(reply.data, dict) else None, reply.cost,
                  None if ok else reply.until, "" if ok else why)


def run(provider: str, folder: Path, prompt: str, write: bool, thread: str, review: bool, update, cancel, own: Path, session: str = ""):
    """A stop ends the CLI and its children. A process exit alone does not confirm a turn."""
    args = command(provider, write, thread, review, own, session)
    reply, code = _stream(args, provider, folder, prompt, thread, verify.LIMIT_SECONDS if review else TIMEOUT, update, cancel)
    if code or reply.failed or not reply.complete or not reply.answer():
        raise RuntimeError("The agent did not complete the turn.")
    return reply.answer(), reply.thread


def _stream(args: list[str], provider: str, folder: Path, prompt: str, thread: str, limit: float, update, cancel) -> tuple[Reply, int]:
    """Start the program of the agent and read its events. Return the reply and the exit code."""
    data = claude_cli.user_message(prompt, []) if provider == "claude" else prompt
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    reply = Reply(thread)
    # Without the variables, the turn can start before the browser tools are ready.
    env = dict(os.environ, MCP_CONNECTION_NONBLOCKING="0", MCP_TIMEOUT="60000")
    with subprocess.Popen(args, cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, **options) as proc:
        ended = threading.Event()

        def watch():
            for _ in range(int(limit * 5)):
                if ended.wait(0.2):
                    return
                if cancel.is_set():
                    break
            verify.stop(proc)

        timer = threading.Thread(target=watch, daemon=True)
        timer.start()
        try:
            verify.send(proc, data.encode("utf-8"))
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    reply.read(event)
                    update(reply.answer(), reply.activity)
            return reply, proc.wait()
        finally:
            ended.set()
            if proc.poll() is None:
                verify.stop(proc)
            timer.join()
