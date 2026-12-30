"""Stream one local provider turn. Only the UI gets the reply. Discard tool input and output."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import uuid
from pathlib import Path

import claude_cli
import codex_cli
import handoff
import verify

PROVIDERS = ("claude", "codex")
TIMEOUT = 24 * 3600  # A turn can wait for a permission while the owner is away. The owner can stop it at any time.
# The check has a shell to run tests, but it must not change the work.
CHECK_DENIED = ["Edit", "Write", "NotebookEdit", *verify.DENIED]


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
        elif kind == "result":
            self.failed = bool(event.get("is_error")) or event.get("subtype") != "success"
            if not self.failed and not self.text and event.get("result"):
                self.text, self.partial = event["result"], ""
            self.complete = not self.failed
        elif kind == "turn.completed":
            self.complete = True
        elif kind == "turn.failed":
            self.failed = True

    def answer(self):
        return (self.text + self.partial).strip()[:64000]


def run(provider: str, folder: Path, prompt: str, write: bool, thread: str, review: bool, update, cancel, own: Path, session: str = ""):
    """A stop ends the CLI and its children. A process exit alone does not confirm a turn."""
    args = command(provider, write, thread, review, own, session)
    limit = verify.LIMIT_SECONDS if review else TIMEOUT
    data = claude_cli.user_message(prompt, []) if provider == "claude" else prompt
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    reply = Reply(thread)
    # Without the variables, the turn can start before the browser tools are ready.
    env = dict(os.environ, MCP_CONNECTION_NONBLOCKING="0", MCP_TIMEOUT="60000")
    with subprocess.Popen(args, cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, **options) as proc:
        ended = threading.Event()

        def watch():
            for _ in range(limit * 5):
                if ended.wait(0.2):
                    return
                if cancel.is_set():
                    break
            verify.stop(proc)

        timer = threading.Thread(target=watch, daemon=True)
        timer.start()
        try:
            proc.stdin.write(data.encode("utf-8"))
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    reply.read(event)
                    update(reply.answer(), reply.activity)
            if proc.wait() or reply.failed or not reply.complete or not reply.answer():
                raise RuntimeError("The agent did not complete the turn.")
            return reply.answer(), reply.thread
        finally:
            ended.set()
            if proc.poll() is None:
                verify.stop(proc)
            timer.join()
