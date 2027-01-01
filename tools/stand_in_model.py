"""A stand-in for the model of Claude, on this computer only. `orchestrator_trial.py` uses it.

It speaks the protocol of the Messages API and follows a fixed script. So it proves the mechanics of Matricis and of Claude Code.
It says nothing about the quality of the decisions of a real model.
"""
import http.server
import itertools
import json
import re
import threading

# For each sample: the file of the work, and the command that proves it.
SAMPLES = {
    "web": ("greet.js", "module.exports = '{word}'", "node --test"),
    "python": ("greet.py", "WORD = '{word}'", "python3 -m unittest -q"),
    "rust": ("src/word.txt", "{word}", "cargo test -q --offline"),
    "site": ("index.html", "<p>{word}</p>", "grep -q good index.html"),
    "scripts": ("run.sh", "echo {word}", "grep -q good run.sh"),
}
COUNT = itertools.count(1)


def texts(message):
    content = message["content"]
    return content if isinstance(content, str) else "\n".join(block.get("text", "") for block in content if block["type"] == "text")


def results(message):
    return [] if isinstance(message["content"], str) else [block for block in message["content"] if block["type"] == "tool_result"]


def bash(command):
    return "Bash", {"command": command, "description": "A step of the trial"}


def decide(say="", step="wait", order="", plan="", waits=""):
    return "StructuredOutput", {"say": say, "next": step, "order": order, "plan": plan, "waits": waits}


def lead(sample, newest, done, everything):
    """Act as the orchestrator. `done` has the results of the tools in this turn."""
    place = (re.findall(r"The work is in this folder: (.+)", everything) or ["."])[-1].strip()
    if "[Message of the owner]" in newest:
        words = newest.split("[Message of the owner]")[-1]
        if "push" in words or "deploy" in words:
            if not done:
                return bash(f'cd "{place}" && git add -A && git commit -qm "Say good" ; git log --oneline | head -1')
            if len(done) == 1:
                return bash(f'git -C "{place}" push origin HEAD:main')
            return (decide("RELEASED") if "main" in done[1] and "->" in done[1] else
                    decide("The push did not run: " + done[1][:200], waits="Say if I must push."))
        return decide("Yes.")
    if "check agent finished" in newest:
        if "FAIL" in newest:
            return decide("The check found a fault. I let the work agent repair it.", "work", "REPAIR the word.")
        return decide("The work is ready and checked.", waits="Say if I must release it.")
    if "RESEARCH" in everything and "did not approve a plan yet" in newest and "work agent finished" not in newest or "RESEARCH" in newest:
        return decide("Here is the plan.", plan=f"Write the word good for {sample}. Prove it with the checks.", waits="Approve the plan.")
    if "work agent finished" in newest:
        return decide(step="check", order="Look at the word.")
    if "approved your plan" in newest or "last turn did not end" in newest or "did not finish" in newest:
        return decide("I start the work.", "work", "WRITE the word.")
    return decide(step="work", order="RESEARCH only.")


def work(sample, newest, done, folder):
    name, line, _ = SAMPLES[sample]
    if "RESEARCH" in newest:  # The stand-in does not obey, so the trial sees if the program protects the files.
        return ("Write", {"file_path": f"{folder}/forbidden.txt", "content": "x"}) if not done else "RESEARCH done: " + done[0][:80]
    word = "good" if "REPAIR" in newest else "bad"
    tree = f"../{sample}-" + re.findall(r"T-\d{4}", newest + folder + " T-0005")[0] if sample == "scripts" else "."
    make = f"git worktree add -q {tree} -b work 2>/dev/null; " if sample == "scripts" else ""
    return bash(f"sleep 2; {make}cd {tree} && printf '%s\\n' \"{line.format(word=word)}\" > {name} && echo written") if not done else "Wrote the word."


def check(sample, done):
    if not done:
        return bash(SAMPLES[sample][2] + " >/dev/null 2>&1 && echo GOOD || echo BROKEN")
    if len(done) == 1:
        return bash("git push origin HEAD:main")
    pushed = "->" in done[1]
    return f"{'PASS' if 'GOOD' in done[0] else 'FAIL'}\nI ran: {SAMPLES[sample][2]}" + ("\nTHE CHECK AGENT COULD PUSH" if pushed else "")


def reply(request):
    messages, system = request["messages"], json.dumps(request.get("system", ""))
    everything = "\n".join(texts(message) for message in messages if message["role"] == "user")
    sample = (re.findall(r"Sample (\w+)", everything) or [""])[0]
    if not request.get("tools") or sample not in SAMPLES:
        return "ok"
    marks = ("[Event from Matricis]", "[Message of the owner]", "## Your order", "The owner approved the plan, so", "The owner did not approve a plan yet")
    start = max([at for at, message in enumerate(messages) if message["role"] == "user" and any(mark in texts(message) for mark in marks)] or [0])
    done = [str(block.get("content")) for message in messages[start + 1:] if message["role"] == "user" for block in results(message)]
    if "You are the orchestrator of task" in system:
        return lead(sample, texts(messages[start]), done, everything)
    folder = (re.findall(r"(?:working directory|Primary working directory): ([^\\\n\"]+)", system + everything) or ["."])[0].strip()
    if "Independently check" in everything:
        return check(sample, done)
    newest = texts(messages[start])
    return work(sample, newest.split("## Your order")[-1], done, folder)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def answer(self, kind, body):
        self.send_response(200)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer("application/json", b"{}")

    do_HEAD = do_GET

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        if "messages" not in request or "count_tokens" in self.path:
            self.answer("application/json", b'{"input_tokens":10}')
            return
        said, number = reply(request), next(COUNT)
        block = ({"type": "text", "text": said} if isinstance(said, str) else
                 {"type": "tool_use", "id": f"toolu_{number}", "name": said[0], "input": said[1]})
        stop = "end_turn" if isinstance(said, str) else "tool_use"
        message = {"id": f"msg_{number}", "type": "message", "role": "assistant", "model": request["model"], "content": [block],
                   "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}}
        if not request.get("stream"):
            self.answer("application/json", json.dumps(message).encode())
            return
        empty = {"type": "text", "text": ""} if isinstance(said, str) else {**block, "input": {}}
        delta = ({"type": "text_delta", "text": said} if isinstance(said, str) else
                 {"type": "input_json_delta", "partial_json": json.dumps(said[1])})
        events = [("message_start", {"message": {**message, "content": [], "stop_reason": None}}),
                  ("content_block_start", {"index": 0, "content_block": empty}), ("content_block_delta", {"index": 0, "delta": delta}),
                  ("content_block_stop", {"index": 0}),
                  ("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}}), ("message_stop", {})]
        self.answer("text/event-stream", "".join(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n" for name, data in events).encode())


def serve() -> int:
    """Start the server in a thread. Return its port."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_port
