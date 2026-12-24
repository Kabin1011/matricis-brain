"""Use a changed product in a real browser, as a user does. Standard library only.

The model sees a picture and a list of the controls. It answers with actions from a short, fixed list, never with code.
The browser has its own empty profile, and it can reach only this computer. Thus the test cannot send data to a
production server from the browser. The owner selects the command that starts the product, and must use test data there.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PROGRAMS = ("msedge", "google-chrome", "chromium", "chrome")
FOLDERS = (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")
LOCAL = ("127.0.0.1", "localhost")
START_SECONDS = 180
SIZE = (1280, 900)

# Give each visible control a number. The page can change after each action, so make the list again each time.
OUTLINE = r"""(() => {
  const kinds = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=tab],[role=menuitem],' +
    '[role=option],[role=checkbox],[role=radio],[role=switch],[contenteditable=true]';
  const controls = [];
  window.__controls = [];
  for (const item of document.querySelectorAll(kinds)) {
    const box = item.getBoundingClientRect(), style = getComputedStyle(item);
    if (box.width < 2 || box.height < 2 || style.visibility === 'hidden' || controls.length >= 150) continue;
    const label = item.getAttribute('aria-label') || (item.labels && item.labels[0] && item.labels[0].innerText) ||
      item.innerText || item.placeholder || item.title || item.name || '';
    const value = item.type === 'password' ? '' : ['INPUT', 'TEXTAREA', 'SELECT'].includes(item.tagName) ? item.value : '';
    controls.push([window.__controls.push(item) - 1, item.getAttribute('role') || item.tagName.toLowerCase(),
      label.trim().replace(/\s+/g, ' ').slice(0, 80), value.slice(0, 80), item.disabled ? 'disabled' : item.checked ? 'checked' : '']
      .filter((part, place) => place < 3 || part).join(' | '));
  }
  return JSON.stringify({path: location.pathname + location.search + location.hash, title: document.title,
    controls, text: document.body.innerText.replace(/\n{2,}/g, '\n').slice(0, 5000)});
})()"""
PLACE = """(() => { const item = window.__controls && window.__controls[%d]; if (!item || !item.isConnected) return 'null';
  item.scrollIntoView({block: 'center'}); const box = item.getBoundingClientRect();
  return JSON.stringify([box.x + box.width / 2, box.y + box.height / 2]); })()"""
CLEAR = """(() => { const item = window.__controls[%d]; item.focus(); if (item.select) item.select(); })()"""
CHOOSE = """(() => { const item = window.__controls[%d], text = %s;
  const option = [...item.options || []].find(one => one.text.trim() === text || one.value === text);
  if (!option) return 'null'; item.value = option.value; item.dispatchEvent(new Event('input', {bubbles: true}));
  item.dispatchEvent(new Event('change', {bubbles: true})); return 'true'; })()"""
KEYS = {"Enter": (13, "\r"), "Escape": (27, ""), "Tab": (9, ""), "ArrowDown": (40, ""), "ArrowUp": (38, ""),
        "ArrowLeft": (37, ""), "ArrowRight": (39, ""), "Backspace": (8, "")}


class BrowserError(Exception):
    """The product or the browser did not start, or the browser stopped."""


class ActionError(Exception):
    """One action is not possible on this page. The model reads this text and can select a different action."""


class _Socket:
    """A WebSocket client for the local browser: text messages only."""

    def __init__(self, url: str):
        parts = urllib.parse.urlsplit(url)
        self._link = socket.create_connection((parts.hostname, parts.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self._link.sendall((f"GET {parts.path} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\n"
                            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        self._file = self._link.makefile("rb")
        if b" 101 " not in self._file.readline():
            raise BrowserError("The browser refused the connection.")
        while self._file.readline().strip():
            pass

    def send(self, text: str) -> None:
        self._frame(1, text.encode())

    def _frame(self, kind: int, data: bytes) -> None:
        size = len(data)
        head = bytes([0x80 | kind, 0x80 | (size if size < 126 else 126 if size < 65536 else 127)])
        head += b"" if size < 126 else struct.pack(">H" if size < 65536 else ">Q", size)
        mask = os.urandom(4)
        self._link.sendall(head + mask + bytes(byte ^ mask[place % 4] for place, byte in enumerate(data)))

    def _read(self, count: int) -> bytes:
        data = self._file.read(count)
        if len(data) < count:
            raise BrowserError("The browser stopped.")
        return data

    def receive(self) -> str:
        parts = []
        while True:
            first, second = self._read(2)
            size = second & 127
            if size > 125:
                size = struct.unpack(">H" if size == 126 else ">Q", self._read(2 if size == 126 else 8))[0]
            data, kind = self._read(size), first & 15
            if kind == 8:
                raise BrowserError("The browser closed the connection.")
            if kind == 9:
                self._frame(10, data)
            elif kind in (0, 1):
                parts.append(data)
                if first & 0x80:
                    return b"".join(parts).decode("utf-8", errors="replace")

    def close(self) -> None:
        self._file.close()
        self._link.close()


def find_browser() -> str:
    for name in PROGRAMS:
        if exe := shutil.which(name):
            return exe
    for root in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        for folder in FOLDERS:
            if (path := Path(os.environ.get(root, "."), folder)).is_file():
                return str(path)
    raise BrowserError("Found no Edge and no Chrome.")


def _stop(process: subprocess.Popen) -> None:
    """Stop a program and all programs that it started."""
    if process.poll() is None or os.name != "nt":
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(20)


def _start(command, **options) -> subprocess.Popen:
    group = {} if os.name == "nt" else {"start_new_session": True}
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, **group, **options)


def _answers(url: str) -> bool:
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=5).close()
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False
    return True


@contextlib.contextmanager
def product(command: str, url: str, folder: Path, seconds: int = START_SECONDS):
    """Start the product of the owner in `folder`, and wait until it answers. Stop it at the end."""
    if urllib.parse.urlsplit(url).hostname not in LOCAL:
        raise BrowserError("The address of the product must be on this computer.")
    if _answers(url):
        # A different copy of the product would give a wrong result, for example the old code.
        raise BrowserError(f"A program already uses {url}. Stop it, or use a different port.")
    with tempfile.TemporaryFile() as output:
        process = _start(command, shell=True, cwd=folder, stdout=output, stderr=output)
        try:
            end = time.time() + seconds
            while not _answers(url):
                if process.poll() is not None or time.time() > end:
                    output.seek(0)
                    text = output.read().decode("utf-8", errors="replace").strip()[-600:]
                    raise BrowserError(f"The product did not start: {command}\n{text}")
                time.sleep(0.5)
            yield
        finally:
            _stop(process)


class Browser:
    """One page of a browser without a window. Use it in a `with` block."""

    def __init__(self, url: str, exe: str = ""):
        self.url, self.errors = url.rstrip("/"), []
        self._profile = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        rules = ", ".join(["MAP * ~NOTFOUND", *[f"EXCLUDE {name}" for name in LOCAL]])
        self._process = _start(
            [exe or find_browser(), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={self._profile.name}",
             f"--host-resolver-rules={rules}", "--no-first-run", "--no-default-browser-check", "--no-proxy-server",
             "--disable-extensions", f"--window-size={SIZE[0]},{SIZE[1]}", *(["--no-sandbox"] if _is_root() else []),
             "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._socket, self._count = None, 0
        try:
            self._socket = _Socket(self._address())
            for name in ("Page", "Runtime", "Log"):
                self._call(f"{name}.enable")
        except BaseException:
            self.close()
            raise

    def _address(self) -> str:
        file, end = Path(self._profile.name, "DevToolsActivePort"), time.time() + 40
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.time() < end and self._process.poll() is None:
            with contextlib.suppress(OSError, IndexError, ValueError):
                port = int(file.read_text().split()[0])
                with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=5) as answer:
                    return next(item["webSocketDebuggerUrl"] for item in json.load(answer) if item["type"] == "page")
            time.sleep(0.2)
        raise BrowserError("The browser did not start.")

    def __enter__(self) -> Browser:
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self) -> None:
        if self._socket:
            self._socket.close()
        _stop(self._process)
        self._profile.cleanup()

    def _call(self, method: str, **params) -> dict:
        self._count += 1
        try:
            self._socket.send(json.dumps({"id": self._count, "method": method, "params": params}))
            while True:
                message = json.loads(self._socket.receive())
                if message.get("id") == self._count:
                    if "error" in message:
                        raise ActionError(message["error"].get("message", "unknown error"))
                    return message["result"]
                self._event(message)
        except OSError as error:
            raise BrowserError(f"The browser does not answer: {type(error).__name__}.") from error

    def _event(self, message: dict) -> None:
        params = message.get("params", {})
        if message.get("method") == "Runtime.exceptionThrown":
            detail = params["exceptionDetails"]
            self.errors.append(str(detail.get("exception", {}).get("description") or detail.get("text"))[:300])
        elif message.get("method") == "Runtime.consoleAPICalled" and params["type"] == "error":
            self.errors.append(" ".join(str(item.get("value") or item.get("description")) for item in params["args"])[:300])
        elif message.get("method") == "Log.entryAdded" and params["entry"]["level"] == "error":
            self.errors.append(f"{params['entry']['text']} {params['entry'].get('url', '')}"[:300])
        elif message.get("method") == "Page.javascriptDialogOpening":
            # An open dialog stops the page. Accept it, and tell the model.
            self.errors.append(f"The page opened a dialog, and the program accepted it: {params['message']}"[:300])
            self._count += 1
            self._socket.send(json.dumps({"id": self._count, "method": "Page.handleJavaScriptDialog", "params": {"accept": True}}))
            self._count -= 1

    def _script(self, text: str):
        result = self._call("Runtime.evaluate", expression=text, returnByValue=True, awaitPromise=True)
        return json.loads(result["result"].get("value") or "null")

    def look(self) -> dict:
        """Return the address, the controls and the text of the page, and the new errors."""
        page = self._script(OUTLINE) or {}
        page["errors"], self.errors = self.errors[-10:], []
        return page

    def picture(self) -> bytes:
        return base64.b64decode(self._call("Page.captureScreenshot", format="png")["data"])

    def settle(self, seconds: float = 1.0) -> None:
        """Let the page work, and collect its events."""
        self._call("Runtime.evaluate", expression=f"new Promise(done => setTimeout(done, {int(seconds * 1000)}))",
                   awaitPromise=True)

    def act(self, action: dict) -> None:
        """Do one action of the model: open, click, type, choose, press or wait."""
        kind, number, text = action["do"], action["control"], action["text"]
        if kind == "open":
            # Only a path. The model cannot select a different server.
            if not text.startswith("/") or text.startswith("//"):
                raise ActionError("Open needs a path that starts with one slash.")
            self._call("Page.navigate", url=self.url + text)
            self.settle(1.5)
        elif kind == "press":
            if text not in KEYS:
                raise ActionError(f"Press needs one of these keys: {', '.join(KEYS)}.")
            code, letters = KEYS[text]
            for state in ("keyDown", "keyUp"):
                more = {"text": letters} if letters and state == "keyDown" else {}
                self._call("Input.dispatchKeyEvent", type=state, key=text, code=text, windowsVirtualKeyCode=code, **more)
        elif kind == "choose":
            self._place(number)
            if not self._script(CHOOSE % (number, json.dumps(text))):
                raise ActionError(f"Control {number} has no option with this text.")
        elif kind in ("click", "type"):
            x, y = self._place(number)
            for state in ("mousePressed", "mouseReleased"):
                self._call("Input.dispatchMouseEvent", type=state, x=x, y=y, button="left", clickCount=1)
            if kind == "type":
                self._script(CLEAR % number)
                self._call("Input.insertText", text=text)
        self.settle()

    def _place(self, number: int) -> list[float]:
        place = self._script(PLACE % number)
        if place is None:
            raise ActionError(f"Control {number} is not on the page now.")
        return place


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0
