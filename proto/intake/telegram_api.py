"""The connection to the Bot API of Telegram. Standard library only."""
from __future__ import annotations

import json
import secrets
import urllib.error
import urllib.request

POLL_SECONDS = 25


class TelegramError(Exception):
    """A request failed. The text never holds the token."""

    def __init__(self, text: str, permanent: bool = False):
        super().__init__(text)
        self.permanent = permanent  # The same request fails again, so do not try it again.


class Api:
    def __init__(self, token: str, base: str = "https://api.telegram.org"):
        self._token, self._base = token, base

    def _open(self, path: str, data: bytes | None, timeout: int, kind: str = "application/json") -> bytes:
        request = urllib.request.Request(f"{self._base}/{path}", data, {"Content-Type": kind})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as reply:
                return reply.read()
        except (urllib.error.URLError, OSError) as error:
            # The address holds the token. Do not put it in the message or in the traceback.
            code = getattr(error, "code", 0)
            detail = str(code or type(error).__name__)
        if code == 409:
            detail = "409. Another copy of the bot is running. Close one of them."
        elif code == 401:
            detail = "401. The token is not correct."
        raise TelegramError(f"Telegram request failed: {detail}", permanent=code in (400, 403, 404))

    def call(self, method: str, http_timeout: int = 30, **values):
        reply = json.loads(self._open(f"bot{self._token}/{method}", json.dumps(values).encode(), http_timeout))
        return reply["result"]

    def send_file(self, chat_id: int, name: str, data: bytes, kind: str = "document", caption: str = "") -> None:
        mark = secrets.token_hex(16)
        head = (f'--{mark}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
                f'--{mark}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'
                f'--{mark}\r\nContent-Disposition: form-data; name="{kind}"; filename="{name}"\r\n'
                f'Content-Type: {"image/png" if kind == "photo" else "text/plain; charset=utf-8"}\r\n\r\n')
        body = head.encode() + data + f"\r\n--{mark}--\r\n".encode()
        self._open(f"bot{self._token}/send{kind.capitalize()}", body, 60, f"multipart/form-data; boundary={mark}")

    def download(self, file_id: str) -> bytes:
        info = self.call("getFile", file_id=file_id)
        return self._open(f"file/bot{self._token}/{info['file_path']}", None, 60)


def pair(api: Api, code: str, timeout: int = POLL_SECONDS) -> dict:
    """Wait until a person sends the code to the bot in a private chat. Return this person.

    The code is only on the screen of the laptop. Thus another person who finds the bot cannot become the owner.
    """
    offset = 0
    while True:
        for update in api.call("getUpdates", http_timeout=timeout + 10, timeout=timeout, offset=offset,
                               allowed_updates=["message"]):
            offset = update["update_id"] + 1
            message = update.get("message", {})
            if message.get("chat", {}).get("type") == "private" and message.get("text", "").strip() == code:
                # Confirm this update, so that the bot does not read the code as work.
                api.call("getUpdates", offset=offset, timeout=0)
                return message["from"]
