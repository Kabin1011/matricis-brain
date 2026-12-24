"""What a call of Claude can reach in Notion, and the text of a change for the owner. Standard library only.

The connection is the Notion connector of the owner's claude.ai account. The bot has no token of Notion.
  - The step that prepares a change can read. The write tools are visible to it, but Claude Code refuses each call.
    The program takes the input of the refused calls as the proposal.
  - The step that writes can do the approved calls only. `notion_guard.py` holds this rule.
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from pathlib import Path

from claude_cli import Reach

SERVER = "claude.ai Notion"
PREFIX = "mcp__claude_ai_Notion__notion-"
READ = ("search", "fetch", "list-pages", "get-teams", "query-data-sources", "get-comments", "get-users")
WRITE = ("update-page", "create-pages", "create-comment")
# These tools stay out of the call. Their definitions alone are about 68,000 tokens. A tool that Notion adds later is
# not in this list, but the call cannot use it: it is not a permitted tool.
OTHER = """calendar-cancel-events calendar-create-events calendar-list-calendar-resources calendar-list-calendars
calendar-list-contacts calendar-list-coworkers-events calendar-list-events calendar-update-events complete-mcp-setup
convert-page-to-skill convert-to-meetings-database create-attachment create-database create-file-upload create-folder
create-meeting-note create-suggested-edit create-view delete-comment delete-databases delete-pages download-attachment
download-skill duplicate-page get-async-task get-context get-data-source-property get-enabled-skills get-file-content
get-file-download-urls get-groups get-self get-session-status get-setup-guide get-sidebar-tabs get-suggested-edit
get-tool-access get-version-changes link-meeting-note-to-calendar-event list-page-backlinks
list-session-events memory-search move-pages query-meeting-notes query-sessions read-session-event
resolve-suggested-edit restore-pages restore-version search-agents search-sessions send-message-to-session
set-comment-reaction set-discussion-resolved spawn-session stop-session update-comment update-data-source
update-folder update-page-favorites update-sidebar-tabs update-skill-settings update-view upload-skill view-version
wait-session""".split()
SETTINGS = {"allowedMcpServers": [{"serverUrl": "https://mcp.notion.com/*"}]}
# A change of these kinds can remove text that the owner does not see on the card.
SAFE_COMMANDS = ("update_properties", "update_content", "insert_content")
SHOWN, MOST_LINES = 500, 20  # Characters of one text on the card, and texts of one change.
_ID = re.compile(r"[0-9a-f]{32}")
# In the text of a page: the pages and databases in it, each with its name on the next line.
_INSIDE = re.compile(r"<(?:page|database|mention)\b([^>]*[^/>])>\s*([^<\n]+)")
_SOURCE = re.compile(r'<data-source url="collection://([0-9a-fA-F-]+)"[^>]*>\s*The title of this Data Source is: ([^\n]+)')
PRIVATE = "private"  # The place of a new page without a parent.
# These words alone name no place: "a new page in my Notion".
_NO_PLACE = set("""a an the to on in into of my me for new page pages note entry create make add write save put call called named
notion workspace tạo ra thêm viết ghi lưu một 1 trang mới tên là vào lên ở trên trong của tôi mình cho""".split())
_PRIVATE = re.compile(r"\b(?:trang|bản|page|mục) (?:riêng|private|nháp|cá nhân)\b|\b(?:private|personal|draft) (?:page|section)\b")
# The name of a new page in a request: tạo trang tên thử A trong B, create a page called "A" in B.
_NAME = re.compile(r"""\b(?:tên(?:\s+trang)?(?:\s+là)?|gọi là|call(?:ed)?|named|titled?)\s*:?\s*(?:["“](?P<quoted>[^"”\n]+)["”]
    |(?P<plain>[^"“\n,;]+?)(?=\s+(?:trong|ở|vào|với|cho|nội dung|in|on|to|under|with|for)\b|[,;\n]|$))""", re.I | re.X)
_LINK = re.compile(r"https://(?:www\.|app\.)?notion\.(?:so|com)/[^\s\"'<>)\\\]]+")


def _names(tools) -> tuple[str, ...]:
    return tuple(PREFIX + name for name in tools)


READER = Reach(allowed=_names(READ), denied=_names(OTHER), settings=SETTINGS, server=SERVER)


def writer(folder: Path, tools: set[str]) -> Reach:
    """Permit the calls in `folder`/approved.json only."""
    guard = {"type": "command", "command": sys.executable, "timeout": 30, "onFailure": "block",
             "args": ["-I", str(Path(__file__).with_name("notion_guard.py")), str(folder)]}
    hidden = _names(OTHER + list(READ)) + tuple(name for name in _names(WRITE) if name not in tools)
    return Reach(denied=hidden, server=SERVER,
                 settings={**SETTINGS, "hooks": {"PreToolUse": [{"matcher": "mcp__.*", "hooks": [guard]}]}})


def ids(value) -> set[str]:
    """Return the ids of pages and databases in a text or in an input."""
    return set(_ID.findall(str(value).replace("-", "").lower()))


def flat(text: str) -> str:
    """Return the words of a text in a form that can be compared."""
    return " ".join(re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", text).casefold()).split())


def names_place(quote: str, words: str) -> bool:
    """True when the quote is in the words of the owner, and says more than "a new page in my Notion"."""
    quote = flat(quote)
    return bool(set(quote.split()) - _NO_PLACE) and f" {quote} " in f" {flat(words)} "


def asks_private(words: str) -> bool:
    """True when the owner asks for a page that no other person sees."""
    return bool(_PRIVATE.search(flat(words)))


def known(trace: list[dict]) -> dict[str, tuple[str, str]]:
    """Return the name and the address of each page, database and teamspace that the step read, by its id."""
    found: dict[str, tuple[str, str]] = {}

    def add(where, name, url="") -> None:
        for item in ids(where):
            old = found.get(item, ("", ""))
            # A search gives also the path. The longer name says more.
            found[item] = (max(old[0], str(name or "").strip(), key=len), link(str(url or "")) or old[1])

    for call in trace:
        if call["failed"] or not call["tool"].startswith(PREFIX):
            continue
        try:
            data = json.loads(call["text"])
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        for item in [entry for key in ("results", "joinedTeams", "otherTeams") for entry in data.get(key) or [] if isinstance(entry, dict)]:
            name = item.get("title") or item.get("name") or ""
            add([item.get("id", ""), item.get("url", "")], f"{item['path']} / {name}" if item.get("path") else name, item.get("url"))
        if data.get("title"):
            text, url = str(data.get("text", "")), data.get("url", "")
            add([call["input"].get("id", ""), url], data["title"], url)
            for where, name in _SOURCE.findall(text):
                add(where, name, url)
            for where, name in _INSIDE.findall(text):
                add(where, name, where)
    return found


def place(call: dict) -> str:
    """Return the place of a new page in words, or "" for all other changes."""
    found = call.get("place", "")
    return "mục Private của bạn trong Notion, chưa ai khác thấy" if found == PRIVATE else found


def new_pages(call: dict) -> bool:
    return call["tool"] == PREFIX + "create-pages"


def _targets(call: dict) -> set[str]:
    data = call["input"]
    return ids([data.get("page_id", ""), data.get("parent", ""), data.get("discussion_id", "")])


def problem(call: dict, read: set[str]) -> str:
    """Return the reason why the owner cannot approve a call, or "". `read` has the ids that the step read."""
    data = call["input"]
    if call["tool"] == PREFIX + "update-page" and data.get("command") not in SAFE_COMMANDS:
        return f"The bot does not permit the command {data.get('command')} of Notion."
    if any(data.get(key) for key in ("allow_deleting_content", "is_skill")):
        return "The bot does not permit a change that can delete content or make a Skill."
    if unknown := _targets(call) - read:
        return f"The step did not read this page or database: {', '.join(sorted(unknown))}"
    if not new_pages(call) and not _targets(call):
        return "The call names no page."
    return ""


def _value(value) -> str:
    if value is None or value == "":
        return "(trống)"
    return ", ".join(map(str, value)) if isinstance(value, list) else str(value)


def title(call: dict) -> str:
    """Return the title of the first new page of a call. In a database, the property of the title can have any name."""
    pages = call["input"].get("pages") or [{}]
    return str((pages[0].get("properties") or {}).get("title") or "trang mới")


def keep_name(call: dict, words: str) -> None:
    """Put back the first words of a name that the model left out: "Matricis" for a page with the name "thử Matricis"."""
    found = [(match["quoted"] or match["plain"]).strip() for match in _NAME.finditer(unicodedata.normalize("NFC", words))]
    pages = call["input"].get("pages") or []
    if not new_pages(call) or len(found) != 1 or len(pages) != 1:
        return
    name, properties = flat(found[0]).split(), pages[0].get("properties") or {}
    for key, value in properties.items():
        short = flat(value).split() if isinstance(value, str) else []
        lost = name[:-len(short)] if short and name[-len(short):] == short else []
        if lost and not set(lost) & (_NO_PLACE | {"nó", "này", "it"}):
            properties[key] = found[0]
            return


def target(call: dict, names: dict[str, tuple[str, str]]) -> tuple[str, str]:
    """Return the name and the address of the page that a call changes, or of the place of a new page."""
    return next((names[item] for item in _targets(call) if names.get(item, ("", ""))[0]), ("", ""))


def _properties(data: dict) -> list[str]:
    return [f"{name}: {_value(value)}" for name, value in (data.get("properties") or {}).items()]


def show(call: dict) -> tuple[str, list[str]]:
    """Return what a call does, and its details. The text comes from the input, not from the words of the model."""
    name, data = call["tool"].removeprefix(PREFIX), call["input"]
    if name == "create-comment":
        return "Thêm bình luận", [data.get("markdown") or str(data.get("rich_text", ""))]
    if name == "create-pages":
        lines = []
        for page in data.get("pages", []):
            lines += [line.replace("title: ", "Tên trang: ", 1) if line.startswith("title: ") else line for line in _properties(page)]
            lines += ([f"Nội dung: {page['content']}"] if page.get("content") else [])
        return f"Tạo {len(data.get('pages', []))} trang mới", lines
    if data.get("command") == "update_content":
        return "Sửa chữ trong trang", [f"{item.get('old_str', '')} -> {item.get('new_str', '') or '(xoá)'}"
                                       + (" (mọi chỗ giống vậy)" if item.get("replace_all_matches") else "")
                                       for item in data.get("content_updates", [])]
    if data.get("command") == "insert_content":
        return "Thêm nội dung vào trang", [str(data.get("content", ""))]
    more = [f"{key}: {data[key]}" for key in ("icon", "cover") if data.get(key)]
    return "Đổi thuộc tính", _properties(data) + more


def full(calls: list[dict]) -> str:
    """Return all text of the changes. The card shows a part of a long text only."""
    parts = []
    for call in calls:
        what, details = show(call)
        parts += [f"{call['number'] + 1}. {what}: {'' if call.get('place') else call['page']} {call['url']}".rstrip(),
                  *([f"Nơi lưu: {place(call)}"] if place(call) else []), *details, ""]
    return "\n".join(parts)


def long(calls: list[dict]) -> bool:
    """True when the card has no room for all text of the changes."""
    details = [show(call)[1] for call in calls]
    return any(len(lines) > MOST_LINES or max(map(len, lines), default=0) > SHOWN for lines in details)


def link(text: str) -> str:
    """Return the first address of a page in a result."""
    found = _LINK.search(text)
    return found.group(0).rstrip(".,") if found else ""
