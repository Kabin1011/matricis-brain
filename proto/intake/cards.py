"""Text that the owner reads on the phone. The sentences are in Vietnamese, the language of the owner.

The commands, their descriptions and the names of the buttons are in Simplified Technical English (D-035).
The task text stays in English.
"""
from __future__ import annotations

import hashlib
import re
import time
import urllib.parse
from html import escape, unescape

import board
import notion
import questions as open_questions

CAPTION = 1024  # Telegram limit for the text below a file.
LIMIT = 4096  # Telegram limit for one message, after the HTML is parsed.
STATE = {"working": "ĐANG MỞ TRONG CLAUDE CODE", "done": "ĐÃ XONG", "approved": "ĐÃ LƯU", "rejected": "ĐÃ BỎ", "replaced": "ĐÃ THAY BẰNG BẢN MỚI", "duplicate": "ĐÃ GỘP"}
TYPE = {"bug": "Lỗi", "change": "Thay đổi", "investigate": "Cần điều tra", "question": "Câu hỏi"}

HELP = ("Gửi hoặc chia sẻ tin của sếp vào đây: chữ, ảnh chụp, file. Tôi hỏi ngay các tin đó là việc gì, "
        "và làm khi bạn chọn: task cho một repo, tìm trên web, hoặc cập nhật Notion.\n\n"
        "Muốn hỏi thì gõ thẳng, không cần lệnh. Tôi trả lời cả khi đang bận, và không sửa gì. Ví dụ:\n"
        "• Task nào nên làm trước?\n"
        "• Gom hết câu hỏi của các task để tôi đi hỏi sếp. (Có câu trả lời thì gửi lại trong một tin.)\n"
        "• Tuần này repo có gì mới?\n"
        "• Nên dùng Stripe hay Paddle?\n\n"
        "Bấm Tasks để xem các task đang mở. Bấm một task để trả lời câu hỏi của nó, mở nó trong Claude Code, hoặc bỏ.\n"
        "Nhiều task nhỏ thì bấm Combine with another task trên một thẻ để gộp lại, làm chung một phiên.\n"
        "Muốn sửa một thẻ: trả lời (reply) vào thẻ, nói cần sửa gì, hoặc gửi thêm ảnh, file.\n"
        "Tin bắt đầu bằng \"nhớ:\" rồi chọn Update Notion: tôi nhớ ghi chú đó cho mọi lần cập nhật Notion.\n"
        "Ẩn hoặc hiện repo: trong app trên máy tính.\n\n"
        "Nút Start plan mở một phiên Claude Code trên máy tính, đúng repo, với yêu cầu đã rõ. Khi phiên hỏi, đưa kế hoạch, "
        "xin phép hoặc báo cáo, tôi gửi thẻ vào đây: bấm nút, hoặc reply vào thẻ. Xong thì bấm Done.\n"
        "Tôi chỉ ghi vào Notion sau khi bạn duyệt thay đổi.")
# The menu of Telegram. The owner wants no more commands: a typed text does the other work (D-038).
COMMANDS = (("tasks", "Show the open tasks"), ("help", "Show the instructions"))
NO_COMMAND = "Tôi chỉ còn hai lệnh: /tasks và /help. Việc khác thì gõ thẳng, không cần dấu /."
SHOW_TASKS, ASK = "Tasks", "Ask Claude"
# The button that stays below the text box of Telegram.
KEYBOARD = {"keyboard": [[{"text": SHOW_TASKS}]], "resize_keyboard": True, "is_persistent": True}
NEWS = ("Bản mới: làm trọn một task ngay ở đây, không cần mở Claude Code.\n\n"
        "• Phiên Claude Code hỏi, đưa kế hoạch, xin phép hoặc báo cáo: tôi gửi thẻ, bạn bấm nút hoặc reply.\n"
        "• Phiên phải xin phép bạn trước khi git push.\n"
        "• Trả lời ở đây, trong app hay trong Claude Code đều được. Câu trả lời đầu tiên được dùng.")
ERRANDS_OF_INBOX = {"web": "research", "notion": "notion"}
REMEMBERED = "Đã nhớ cho mọi lần cập nhật Notion sau này:\n{note}\n\nĐể xoá: gõ \"nhớ:\" không kèm gì, rồi chọn Update Notion."
FORGOTTEN = "Đã xoá ghi chú về Notion."
CANNOT_READ = {
    "voice": "Tôi chưa nghe được tin thoại. Bạn dùng nút micro của bàn phím để đọc thành chữ nhé.",
    "audio": "Tôi chưa nghe được file âm thanh. Bạn gửi nội dung bằng chữ nhé.",
    "video": "Tôi chưa xem được video. Bạn chụp màn hình lúc có lỗi rồi gửi ảnh nhé.",
    "video_note": "Tôi chưa xem được video. Bạn chụp màn hình lúc có lỗi rồi gửi ảnh nhé.",
    "animation": "Tôi chưa xem được ảnh động. Bạn gửi ảnh chụp nhé.",
    "sticker": "Tôi không đọc sticker.",
    "location": "Tôi không đọc vị trí. Bạn gửi địa chỉ bằng chữ nhé.",
    "contact": "Tôi không đọc danh bạ. Bạn gửi nội dung bằng chữ nhé.",
}
NOT_LOADED = "Tôi không tải được file này từ Telegram (giới hạn là 20 MB). Bạn gửi lại bản nhỏ hơn, hoặc gửi bằng chữ nhé."
PICK = "{n} tin này là việc gì? Tôi làm ngay sau khi bạn chọn."
CLEARED = "Đã bỏ {n} tin, không tạo task."
INTERRUPTED = "Lần làm trước bị ngắt giữa chừng. Chưa có gì thay đổi."
WRITE_INTERRUPTED = ("Bị ngắt trong lúc ghi vào Notion, nên có thể đã ghi một phần. Xem trang trong Notion trước. "
                     "Nút Try again đọc lại Notion rồi soạn thay đổi mới.")
STEP = {
    "english": "{id}: đang dịch task sang tiếng Anh kỹ thuật (ASD-STE100).",
    "research_web": "{id}: đang tìm và đọc nguồn trên web.",
    "notion": "{id}: đang đọc Notion và soạn thay đổi. Chưa ghi gì.",
    "write": "{id}: đang ghi thay đổi bạn đã duyệt vào Notion.",
}
STEP_NAMES = {"open": "mở phiên Claude Code", "intake": "đọc tin", "english": "viết tiếng Anh", "read": "đọc tin", "compare": "so các task",
              "revise": "sửa task", "web": "tìm trên web", "research_web": "tìm trên web", "notion": "soạn thay đổi Notion",
              "write": "ghi vào Notion"}
INBOX = "Tin mới"
HELD = ("{name}: tạm dừng ở bước {step} vì các agent của bước này đều hết hạn mức. "
        "Các bước đã xong được giữ lại. Dự kiến có hạn mức lại lúc {time}, tôi sẽ báo để bạn bấm Continue.")
QUOTA_BACK = "{name}: có thể đã có hạn mức lại. Bấm Continue để chạy tiếp từ bước đang dở."
FAILED_STEP = "{id}: chưa xong vì lỗi: {error}\nBấm lại nút trên thẻ để thử lại."
OPENED = ("{id}: đã mở phiên Claude Code trong {repo}, chạy nền trên máy tính.\n"
          "Khi phiên cần bạn, tôi gửi thẻ vào đây. Muốn xem toàn bộ phiên: app Claude, mục Code, phiên \"{name}\".\n"
          "Làm xong thì bấm Done.")
IN_SESSION = "Task này đang mở trong Claude Code. Reply vào thẻ mới nhất của phiên, hoặc nói thẳng trong phiên đó."
OLD_BUTTON = "Nút này của bản cũ, không dùng nữa. Bấm Tasks để xem task."
READING = "Đang đọc {n} tin. Thường mất dưới một phút."
FAILED = "Chưa đọc được: {error}\nTin vẫn còn trong hộp."
NOTHING = "Không có task nào trong các tin này."
NO_WAITING = "Không có task nào đang mở."
CLOSED = "Task này đã được xử lý trước đó."
REVISING = "Đang sửa {id} theo ý bạn."
ASK_BOSS = ("Câu hỏi để gửi lại sếp (chạm để copy). Khi sếp trả lời, gửi câu trả lời vào đây rồi chọn task này:")
TELL_BOSS = "Tin để gửi sếp (chạm để copy):"
FORM_LINK = ("Gửi link này cho sếp, chọn loại rồi điền:\n{url}\n\nCó ảnh hay file thì trang gói tất cả thành một file .zip. "
             "Sếp gửi file đó cho bạn, bạn chuyển nguyên file vào đây.\n\n"
             "Nếu sếp không muốn mở link, gửi một trong hai mẫu dưới. Ảnh và file thì gửi ngay sau mẫu.")
FORM_SUBMIT = ("Gửi link này cho sếp, và chỉ cho sếp, vì ai có link cũng gửi được yêu cầu cho bạn:\n{url}\n\n"
               "Sếp điền xong bấm Submit. Yêu cầu đến đây kèm nút Accept, và tôi chỉ tạo task khi bạn bấm nút đó.\n\n"
               "Nếu sếp không muốn mở link, gửi một trong hai mẫu dưới. Ảnh và file thì gửi ngay sau mẫu.")
FORM_ACCEPTED = "Đã nhận yêu cầu này."
FORM_REJECTED = "Đã từ chối. Không có task nào được tạo."
FORM_AGAIN = "Tôi chưa tải được file này vì mất kết nối. Bạn bấm Accept lại sau ít phút."
FORM_TOO_OLD = "Telegram không đưa lại cho tôi file này nữa. Bạn chuyển tiếp chính tin có file đó vào đây, tôi sẽ đọc."
FORM_TEXT = "Gửi một trong hai mẫu dưới cho sếp. Cột có (*) là bắt buộc. Ảnh và file thì gửi ngay sau mẫu."
MISSING = "Còn thiếu cột, nên chưa duyệt được. Trả lời thẻ này theo dạng \"Tên cột: nội dung\"."
NO_QUESTIONS = "Không có câu hỏi nào."
CHECK = "Cần bạn xem lại:"


JOINED = "Đã gộp vì trùng yêu cầu:"
JOIN_CLOSED = "Một trong hai task đã được xử lý trước đó, nên không gộp được."
BOTH_STARTED = ("{key} và {first} có vẻ trùng nhau, nhưng cả hai đang mở trong Claude Code nên tôi không gộp.\nVì sao: {reason}\n"
                "Nếu đúng là trùng, bấm Reject trên thẻ của một trong hai.")
SPLIT = "Đã tách ra thành task riêng."
COMBINE_WITH = ("Gộp task nào vào {id}? {id} sẽ có đủ việc, câu hỏi và ảnh của các task được gộp, và tất cả chỉ dùng một phiên Claude Code "
                "và một lần kiểm tra. Gộp nhầm thì bấm Split để tách lại.")
COMBINE_CLOSED = "Không gộp được, vì một trong các task này đã đóng, đang mở trong Claude Code, hoặc thuộc repo khác."
COMBINE_MISSING = "Một trong các task này còn thiếu cột bắt buộc. Điền xong rồi gộp."
REWRITTEN = "Nội dung đã được viết lại sau khi gộp, nên tôi không tách tự động được. Reply vào thẻ của task chung và nói phần cần bỏ."
MOVE_REPO = "{id} thuộc repo nào?"
NO_REPO = "Không có repo này trong file bot.json."
NEW_REPOS = "Đã thêm vào danh sách chọn repo, vì bạn đã dùng Claude Code hoặc Codex ở đó:\n{list}\n\nKhông cần thì bấm ẩn ở dưới. Muốn hiện lại, mở app trên máy tính."
BAD_SETTINGS = "File bot.json có lỗi, nên tôi vẫn dùng cài đặt cũ: {error}"
REFUSED = {"no_repo": NO_REPO, "closed": CLOSED, "missing": MISSING, "in_session": IN_SESSION, "join_closed": JOIN_CLOSED,
           "combine_closed": COMBINE_CLOSED, "combine_missing": COMBINE_MISSING, "rewritten": REWRITTEN}
REFUSED["check_unavailable"] = "This check is not available now. Open Tasks to see the current step."
REFUSED["checking"] = "The check is in progress. Review the result before you select Done."
REFUSED.update(agent_missing="The selected CLI is unavailable. Check the installation and restart the bot.",
               agent_busy="Wait for the current turn or stop it first.",
               stale_turn="This task changed. Read the current turn and try again.",
               empty_message="Write a message first.")
REFUSED["stale_check"] = "The check or session changed. Open the task and review the latest result."
REFUSED["no_author"] = "Claude Code did not take the request. The check is still available. Select Open again and try again."


def _cut(text: str, size: int) -> str:
    return text if len(text) <= size else text[:size - 1].rstrip() + "…"


def _list(title: str, items: list[str], count: int, size: int) -> list[str]:
    if not items:
        return []
    lines = [f"\n<b>{title}</b>"] + [f"• {escape(_cut(item, size))}" for item in items[:count]]
    if len(items) > count:
        lines.append(f"(còn {len(items) - count} mục, xem đủ trong app)")
    return lines


def card(row: dict) -> str:
    """Return the HTML of one card. It uses the longest texts that fit in one message."""
    return _fit(lambda scale: _card(row, scale))


def _repo(source: dict) -> str:
    return f" · {escape(source['repo'])}" if source.get("repo") else ""


def _card(row: dict, scale: float) -> str:
    draft = row["draft"]
    head = f"<b>{row['id']} · {TYPE[draft['type']]}{_repo(draft)}</b>"
    if row["state"] in STATE:
        head = f"<b>[{STATE[row['state']]}]</b> {head}"
    result = draft.get("verify") or {}
    chat = draft.get("live")
    if chat and chat.get("lead") and row["state"] == "working":
        return _led(row, chat, result, scale)
    if chat and row["state"] == "working":
        stage = "Check" if result else "Plan" if chat["stage"] == "plan" else "Work"
        title = chat["provider"].title() + " · " + stage
        head = f"<b>{row['id']} · {title}{_repo(draft)}</b>"
        if chat["busy"]:
            head += "\nThe agent is working."
        elif chat.get("error"):
            head += "\n" + escape(chat["error"])
        else:
            head += "\n" + escape(_cut(row.get("reply", ""), int(1400 * scale)))
        head += "\nReply to this card to message the agent."
    elif row["state"] == "working" and result.get("manual"):
        title = {"runs": "Check in progress", "error": "Check stopped", "failed": "Review the faults", "passed": "Review the result"}
        head += "\n<b>" + title[result["state"]] + "</b>\n" + escape(_cut(result["summary"], int(800 * scale)))
        for item in [one for one in result.get("items", []) if one["result"] != "met"][:3]:
            head += "\n" + escape(_cut(f"{item['result']}: {item['text']}", int(160 * scale)))
    elif row.get("can_check") and not result:
        head += "\nStart check compares the current files with the request. It does not push or close the task."
    ask = [("(chặn việc) " if item["blocking"] else "") + item["text"] for item in draft["questions"]]
    same = draft.get("same")
    repeats = [("Có thể trùng", [f"{same['id']}: {same['reason']}"], 1, 300)] if same and row["state"] == "draft" else []
    below = row.get("repeats", [])
    repeats.append(("Đã gộp vào task này", [f"{item['id']}: {item['draft']['title']}" for item in below if _combined(item)], 8, 120))
    repeats.append(("Đã được nhắc lại", [": ".join([item["id"], "; ".join(item["draft"]["same"]["adds"]) or "không có gì mới"])
                                         for item in below if not _combined(item)], 4, 260))
    if "form" in draft:
        # The form text shows the reason, the wanted result and the exact words already.
        ask = [item["text"] for item in draft["questions"][len(draft["missing"]):]]
        sections = repeats + [("Còn thiếu, chưa duyệt được", draft["missing"], 13, 80), ("Bạn ghi thêm", draft.get("notes", []), 4, 300)]
        size = 1800
    else:
        sections, size = repeats + [("Vì sao", [draft["why"]], 1, 250)], 600
    sections += [
        ("Tôi tự giả định", draft["assumptions"], 3, 160), ("Câu hỏi còn mở", ask, 4, 200),
    ]
    if "form" not in draft:
        sections.insert(len(repeats), ("Bạn đã trả lời", [_answers(text) for text in draft.get("notes", [])], 4, 400))
        sections += [("Xong khi", draft["done_when"], 4, 180), ("Sếp nói", row["quotes"], 3, 160)]
    pictures, files = row.get("attached", (0, 0))
    if pictures or files:
        head += f"\nĐã nhận kèm: {pictures} ảnh, {files} file"
    lines = [head, f"<b>{escape(_cut(draft['title'], 120))}</b>", "", escape(_cut(draft["what"], int(size * scale)))]
    for title, items, count, width in sections:
        lines += _list(title, items, count, int(width * scale))
    return "\n".join(lines)


# The words for the agent that works now.
LED = {"lead": "The orchestrator works.", "work": "The work agent works.", "review": "The check agent works."}


def _led(row: dict, chat: dict, result: dict, scale: float) -> str:
    """Return the card of a task that has an orchestrator. The owner knows the task, so the card has only the news."""
    draft, size = row["draft"], int(3200 * scale)
    lines = [f"<b>{row['id']}{_repo(draft)}</b>", f"<b>{escape(_cut(draft['title'], 120))}</b>", ""]
    if chat["busy"]:
        lines.append(LED[chat["busy_kind"]])
    elif chat.get("error"):
        lines.append(escape(chat["error"]))
    else:
        text = row.get("reply", "")
        lines.append(escape(_cut(text, size)))
        if len(text) > size:
            lines.append("The full text is in the app.")
    if chat.get("waits"):
        lines += ["", f"<b>{escape(_cut(chat['waits'], 400))}</b>"]
    if not chat["busy"] and check_key(result):
        words = {"passed": "passed", "failed": "found faults", "error": "did not finish"}
        lines += ["", f"Independent check: {words[result['state']]}."]
    return "\n".join([*lines, "", "Reply to this card to talk to the orchestrator."])


def _combined(item: dict) -> bool:
    return bool(item["draft"]["same"].get("combined"))


def _answers(note: str) -> str:
    return note.replace("Question: ", "").replace("\nAnswer: ", " Trả lời: ").replace(open_questions.DECIDE_TEXT, "để tôi tự quyết")


def joined(rows: list[dict], firsts: dict[int, dict]) -> tuple[str, dict]:
    """Return one message about all joined tasks, with a button to split each of them."""
    lines, keys = [JOINED], []
    for row in rows:
        same = row["draft"]["same"]
        first = firsts[same["number"]]
        lines += ["", f"{row['id']} vào {first['id']}: {_cut(first['draft']['title'], 90)}",
                  f"Vì sao: {_cut(same['reason'], 200)}",
                  f"Thông tin mới: {_cut('; '.join(same['adds']), 300)}" if same["adds"] else "Không có thông tin mới."]
        if first["state"] == "working" and same["adds"]:
            lines.append(f"{first['id']} đang mở trong Claude Code. Bạn nói thêm thông tin này trong phiên đó.")
        keys.append([_button(f"Split {row['id']}", "split", row["number"])])
    return "\n".join(lines), {"inline_keyboard": keys}


def check_key(result: dict) -> str:
    """Identify the result that the owner read."""
    if result.get("state") not in ("passed", "failed", "error") or result.get("again"):
        return ""
    return result.get("session") or str(int(result.get("at", 0) * 1000))


def buttons(row: dict) -> dict:
    number = row["number"]
    live = row["draft"].get("live") or {}
    provider = live.get("provider", "")

    def agent(label, action, token=""):
        return _button(label, "agent", f"{action}:{number}:{provider}:{token}")

    if live and row["state"] in ("done", "rejected"):
        return {"inline_keyboard": [[agent("Reopen", "reopen")]]}
    if live.get("busy"):
        return {"inline_keyboard": [[agent("Stop", "stop", live["turn"])]]}
    if live.get("lead") and row["state"] == "working":
        # The orchestrator selects the steps, so there is no button for a stage (D-065).
        approve = [[agent("Approve the plan", "approve", live["plan"])]] if live.get("plan") else []
        return {"inline_keyboard": [*approve, [_button("Done", "done", number), _button("Reject", "reject", number)]]}
    if live and row["state"] == "working":
        keys = []
        if live["stage"] == "plan":
            keys.append([agent("Approve and edit files", "approve", live["plan"])] if live.get("plan")
                        else [agent("Start plan", "plan", live["turn"])])
        else:
            result = row["draft"].get("verify") or {}
            if key := check_key(result):
                keys.append([_button("Request changes", "revise", f"{number}:{key}")])
            keys.append([agent("Run check again" if result else "Start check", "review"), _button("Done", "done", number)])
            if provider == "claude":
                keys.append([agent("Check in a browser", "review", "browser")])
        keys.append([_button("Reject", "reject", number)])
        return {"inline_keyboard": keys}
    if row["state"] == "working":
        result = row["draft"].get("verify") or {}
        keys = []
        if key := check_key(result):
            keys.append([_button("Request changes", "revise", f"{number}:{key}")])
        if row.get("can_check") and result.get("state") != "runs":
            keys.append([_button("Run check again" if result else "Start check", "check", number)])
        if result.get("state") != "runs":
            keys.append([_button("Open again", "open", number), _button("Done", "done", number)])
        return {"inline_keyboard": [*keys, [_button("Reject", "reject", number)]]}
    if row["state"] != "draft":
        return {"inline_keyboard": [[_button("Open again", "open", number)]] if board.can_open(row) else []}
    keys = [[_button("Reject", "reject", number)], []]
    if row["draft"]["questions"]:
        keys[1].append(_button("Questions for requester", "ask", row["batch"]))
    if not row["draft"].get("missing"):
        plans = [_button("Plan with " + name.title(), "agent", f"plan:{number}:{name}:") for name in row.get("providers", [])]
        keys.insert(0, plans or [_button("Start plan", "open", number)])
    if "same" in row["draft"]:
        keys.insert(0, [_button(f"Same request as {row['draft']['same']['id']}", "join", number)])
    if row.get("can_move"):
        keys[-1].append(_button("Change repository", "repo", number))
    if row.get("can_combine"):
        keys.append([_button("Combine with another task", "with", number)])
    keys += [[_button(f"Split {item['id']}", "split", item["number"])] for item in row.get("repeats", [])
             if _combined(item) and item["draft"]["same"]["number"] == number][:MOST_COMBINED]
    keys = answer_button(f"d{number}", row["draft"]["questions"]) + keys
    return {"inline_keyboard": [line for line in keys if line]}


def combine_buttons(row: dict, others: list[dict], same_chat: int) -> dict:
    """Return one button for each task that can go into this one. The first `same_chat` tasks are from the same chat."""
    keys = [[_button(_cut(f"{other['id']}: {other['draft']['title']}", 60), "combine", f"{row['number']}:{other['number']}")]
            for other in others[:MOST_COMBINED]]
    if same_chat > 1:
        keys.insert(0, [_button(f"All {same_chat + 1} tasks from this chat", "combine", f"{row['number']}:all")])
    return {"inline_keyboard": keys}


def button_names(key: str, row: dict) -> list[str]:
    """Return the names of the buttons on the card of a task or an errand. For `key`, see board.py."""
    keys = {"d": buttons, "n": errand_buttons}[key[0]](row)
    return [button["text"] for line in keys["inline_keyboard"] for button in line]


def repo_buttons(action: str, names: list[str]) -> dict:
    """Return one button for each repository. `action` is "inbox", or "move" with the number of a draft."""
    keys = [_button(name, action, name) for name in names]
    return {"inline_keyboard": [keys[start:start + 2] for start in range(0, len(keys), 2)]}


def picker(repos: list[str], answers: list[tuple[str, str]]) -> dict:
    """Return the buttons that say what new messages are for. `answers` are the tasks that wait for an answer."""
    keys = [[_button(ASK, "talk", 0)] + ([_button("Answers to open questions", "talk", "answers")] if answers else []), *repo_buttons("inbox", repos)["inline_keyboard"]]
    keys.append([_button("Web research", "web", 0), _button("Update Notion", "notion", 0)])
    keys += [[{"text": _cut(f"Answer for {text}", 60), "callback_data": data}] for data, text in answers]
    return {"inline_keyboard": [*keys, [_button("Remove these messages", "clear", 0)]]}


def to_copy(title: str, text: str) -> str:
    """Return the HTML of a text that the owner copies with one touch."""
    return _fit(lambda scale: f"{escape(title)}\n\n<code>{escape(_cut(text, int(3500 * scale)))}</code>")


def _step_name(work: dict) -> str:
    return " ".join(filter(None, [work.get("id"), STEP_NAMES.get(work.get("step", ""), work.get("step", ""))]))


def later(work: dict) -> str:
    """Return the answer to a button while the bot works. Telegram permits 200 characters."""
    return _cut(f"Đã nhận. Tôi đang làm việc khác ({_step_name(work)}), xong sẽ làm việc này.", 200)


def _minutes(seconds: float) -> str:
    return "chưa tới 1 phút" if seconds < 60 else f"{int(seconds // 60)} phút"


TODO = {"answer": "{n} câu hỏi chờ bạn", "open": "sẵn sàng để làm", "in_session": "đang mở trong Claude Code", "session_waits": "Claude Code chờ bạn",
        "approve_errand": "chờ duyệt thay đổi Notion", "retry": "bị lỗi, thử lại được",
        "running": "đang làm", "done": "đã xong"}
# The name of the button in the list says what the owner does next.
DO = {"answer": "Answer", "open": "Start", "in_session": "Open", "session_waits": "Open",
      "approve_errand": "Approve change", "retry": "Try again", "running": "Open", "done": "Open"}
PAGE = 8  # Tasks in one message.
MOST_COMBINED = 8  # Buttons for the tasks to combine, or to split.


def status(work: dict, now: float, tasks: list[dict], held: list[dict], inbox: int, page: int = 0) -> tuple[str, dict]:
    """Return what the bot does now and the list of tasks, with one button for each task."""
    lines = [f"Đang làm: {_step_name(work)}, đã {_minutes(now - work['since'])}." if work else "Tôi đang rảnh."]
    lines += [f"Chờ hạn mức: {entry['task'] or INBOX} ({STEP_NAMES.get(entry['step'], entry['step'])})." for entry in held]
    if inbox:
        lines.append(f"{inbox} tin mới chưa chọn việc.")
    if not any(item["next"] != "done" for item in tasks):
        lines.append(NO_WAITING)
    group = ""
    for item in tasks[page * PAGE:(page + 1) * PAGE]:
        name = "Đang làm" if item["next"] in ("running", "in_session") else "Xong gần đây" if item["next"] == "done" else "Cần bạn"
        if name != group:
            lines += ["", f"{name}:"]
            group = name
        now = f" ({_cut(item['now'].rstrip('.'), 120)})" if item.get("now") else ""
        lines.append(f"• {item['id']}, {TODO[item['next']].format(n=item['questions'])}{now}: {_cut(item['title'], 90)}")
    keys = [[_button(_cut(f"{DO[item['next']]}: {item['id']} {item['title']}", 48), "card", item["key"])]
            for item in tasks[page * PAGE:(page + 1) * PAGE]]
    count = sum(item["questions"] for item in tasks if item["key"][0] == "d" and item["next"] != "done")
    if count > 1:
        keys.insert(0, [_button(f"All {count} questions in one list", "qlist", 0)])
    turn = [_button("Previous", "list", page - 1)] if page else []
    turn += [_button(f"Next ({len(tasks) - (page + 1) * PAGE})", "list", page + 1)] if len(tasks) > (page + 1) * PAGE else []
    return "\n".join(lines), {"inline_keyboard": [*keys, turn] if turn else keys}


# The questions of a task, one at a time
def answer_button(key: str, questions: list[dict]) -> list[list[dict]]:
    if not questions:
        return []
    return [[_button(f"Answer {len(questions)} question{'s' if len(questions) > 1 else ''}", "q", f"{key}:0")]]


TYPE_ANSWER = "Gõ câu trả lời cho câu này rồi gửi."
GIVEN = {open_questions.DECIDE: "Để tôi tự quyết, và ghi lại lựa chọn", open_questions.REQUESTER: "Để hỏi sếp"}


def _given(answer: dict) -> str:
    return GIVEN.get(answer["kind"], answer["text"])


def question(row: dict, key: str, index: int, answers: dict[int, dict]) -> tuple[str, dict]:
    """Return the HTML and the buttons of one question."""
    items = board.questions(row)
    item, form = items[index], open_questions.is_form(row)
    text = f"Sếp chưa điền cột: {item['text'].rstrip(':')}" if form else item["text"]
    lines = [f"<b>{row['id']} · Câu {index + 1}/{len(items)}{' · chặn việc' if item['blocking'] else ''}</b>", escape(_cut(row["draft"]["title"], 120)),
             "", f"<b>{escape(_cut(text, 900))}</b>"]
    options = [_cut(option, 300) for option in item.get("options") or []]
    if item.get("why"):
        lines.append(f"Vì sao cần: {escape(_cut(item['why'], 300))}")
    lines += ["", *[f"{number}. {escape(option)}" for number, option in enumerate(options, 1)]] if options else []
    if index in answers:
        lines += ["", f"Bạn đã chọn: {escape(_cut(_given(answers[index]), 500))}"]
    lines += ["", "Muốn tự viết: bấm Type answer, hoặc reply vào tin này."]
    keys = [[_button(_cut(f"{number}. {option}", 48), "qpick", f"{key}:{index}:{number - 1}")] for number, option in enumerate(options, 1)]
    keys.append([_button("Type answer", "qtype", f"{key}:{index}")] + ([] if form else [_button("You decide", "qpick", f"{key}:{index}:{open_questions.DECIDE}")])
                + [_button("Ask requester", "qpick", f"{key}:{index}:{open_questions.REQUESTER}")])
    keys.append(([_button("Back", "q", f"{key}:{index - 1}")] if index else [])
                + [_button("Skip" if index + 1 < len(items) else "Finish", "q", f"{key}:{index + 1}")])
    return "\n".join(lines), {"inline_keyboard": keys}


def answers_card(row: dict, key: str, answers: dict[int, dict]) -> tuple[str, dict]:
    """Return the HTML and the buttons of the list of answers. Nothing changes before the owner sends them."""
    items = board.questions(row)
    lines = [f"<b>{row['id']} · Câu trả lời của bạn</b>"]
    for index, item in enumerate(items):
        lines += ["", escape(_cut(item["text"], 200)), f"<b>{escape(_cut(_given(answers[index]), 300)) if index in answers else 'Chưa trả lời'}</b>"]
    kinds = {answer["kind"] for answer in answers.values()}
    keys = []
    if kinds - {open_questions.REQUESTER}:
        keys.append([_button("Send answers", "qsend", key)])
    if open_questions.REQUESTER in kinds:
        keys.append([_button("Questions for requester", "qcopy", key)])
    keys.append([_button("Back", "q", f"{key}:{len(items) - 1}"), _button("Answers of all tasks", "qreview", 0)])
    return "\n".join(lines), {"inline_keyboard": keys}


ANSWERS_SENT = "{id}: đã nhận câu trả lời, đang cập nhật."

# The questions of all tasks together
ONE_REPLY = "Answer in one message"
LIST_END = ("Khi có câu trả lời, bấm nút dưới rồi gõ, dán hoặc forward cả tin vào đây. Không cần theo thứ tự. Gõ tắt cũng được, ví dụ: 1a 2b.\n"
            "Tôi ghép vào từng câu và cho bạn xem lại. Bạn bấm gửi thì các task mới đổi.")
TYPE_ALL = "Gõ, dán hoặc forward tin trả lời vào đây. Một tin trả lời được nhiều câu."
NO_OPEN = "Không task nào có câu hỏi đang mở."
CHANGED = "Các câu trả lời đã đổi sau tin đó. Bạn xem lại bản này rồi gửi."


def question_list(items: list[dict]) -> list[str]:
    """Return all open questions as plain text that the owner can copy. A long list has more than one message."""
    tasks = list(dict.fromkeys(item["key"] for item in items))
    blocks = [f"{len(items)} câu hỏi đang mở ở {len(tasks)} task"]
    for key in tasks:
        mine = [item for item in items if item["key"] == key]
        for item in mine:
            text = f"Sếp chưa điền cột: {item['question']['text'].rstrip(':')}" if item["form"] else item["question"]["text"]
            lines = [f"\n{item['id']}: {item['title']}"] if item is mine[0] else []
            lines.append(f"{item['n']}. {text}")
            lines += [f"    {chr(97 + place)}) {option}" for place, option in enumerate(item["question"].get("options") or [])]
            blocks.append(_cut("\n".join(lines), LIMIT - 100))
    pages = [""]
    for block in blocks:
        if pages[-1] and len(pages[-1]) + 1 + len(block) > LIMIT:
            pages.append("")
        pages[-1] = (pages[-1] + "\n" + block).strip("\n")
    return pages


def list_buttons(answered: bool) -> dict:
    keys = [[_button(ONE_REPLY, "qall", 0)]] + ([[_button("See my answers", "qreview", 0)]] if answered else [])
    return {"inline_keyboard": keys}


def mark_of(ready: dict) -> str:
    """Return a mark of the answers on a card. A button has no room for the answers, and the bot sends only the ones that the owner saw."""
    text = repr(sorted((key, sorted((index, item["kind"], item["text"]) for index, item in answers.items())) for key, answers in ready.items()))
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def review(items: list[dict], ready: dict, row: dict | None = None) -> tuple[str, dict]:
    """Return the HTML and the buttons of all answers that wait for the owner. `row` is the message that gave the last ones."""
    answered = [item for item in items if item["index"] in ready.get(item["key"], {})]
    unused = (row or {}).get("not_used", "")

    def text(scale: float) -> str:
        lines = [f"<b>Xem lại {len(answered)} câu trả lời</b>" if answered else "<b>Chưa có câu trả lời nào</b>"]
        if row and not row["matched"]:
            lines.append("Tôi không thấy câu trả lời rõ ràng nào trong tin vừa rồi.")
        for item in answered:
            lines += ["", f"<b>{item['n']}.</b> {item['id']}: {escape(_cut(item['question']['text'], int(200 * scale) + 20))}",
                      f"→ <b>{escape(_cut(_given(item['given']), int(500 * scale) + 20))}</b>"]
        if left := [str(item["n"]) for item in items if item not in answered]:
            lines += ["", f"Chưa trả lời: câu {', '.join(left)}."]
        if unused:
            lines += ["", f"Phần chưa dùng đến: {escape(_cut(unused, int(700 * scale) + 20))}"]
        return "\n".join([*lines, "", "Chưa có gì gửi vào task."] if answered else lines)
    keys = []
    if answered:
        where, mine = f"{len(ready)} task{'s' if len(ready) > 1 else ''}", mark_of(ready)
        keys.append([_button(f"Send to {where}", "qsendall", mine)])
        change = [_button(f"Change {item['n']}", "q", f"{item['key']}:{item['index']}") for item in answered[:20]]
        keys += [change[start:start + 4] for start in range(0, len(change), 4)]
    if len(answered) < len(items):
        keys.append([_button(ONE_REPLY, "qall", 0)])
    if unused:
        keys.append([_button("Make a task from the unused part", "talkrest", row["number"])])
    return _fit(text), {"inline_keyboard": keys}


# Questions of the owner to Claude
READS_CODE = "Đang đọc code của {repo}. Thường mất dưới một phút."
WHICH_REPO = "Câu này cần đọc code. Bạn hỏi về repo nào?"
NEEDS_WEB = "Câu này cần tìm trên web. Bấm nút dưới, tôi tìm và ghi nguồn."


def talk(row: dict) -> str:
    """Return the plain text of an answer."""
    if row["state"] == "failed":
        until = f" Dự kiến có lại lúc {_clock(row['until'])}." if row.get("until") else ""
        return "Tôi chưa trả lời được vì các agent đều hết hạn mức." + until if row["error"] == "quota" else f"Tôi chưa trả lời được: {_cut(row['error'], 300)}"
    if row.get("ask_repo"):
        return WHICH_REPO
    if row["look"] == "web":
        return NEEDS_WEB
    lines = [_cut(row["answer"].strip() or "Tôi không có câu trả lời.", 3000)]
    if row["places"]:
        lines += ["", "Đọc ở:"] + [f"• {place['path']}{':' + str(place['line']) if place['line'] else ''}" for place in row["places"]]
    if row.get("commit"):
        lines += ["", f"Theo code của {row['repo']} ở {row['commit']}."
                  + (" Không lấy được bản mới nhất từ GitHub, nên bản này có thể cũ." if row.get("old") else "")]
    return "\n".join(lines)


def _clock(moment: float) -> str:
    there = time.localtime(moment)
    return time.strftime("%H:%M" if there[:3] == time.localtime()[:3] else "%H:%M %d/%m", there)


def talk_buttons(row: dict, tasks: list[dict], repos: list[str]) -> dict:
    """Return the next actions of the owner. `tasks` are the tasks that the answer names."""
    number = row["number"]
    if row["state"] == "failed":
        return {"inline_keyboard": [[_button("Try again", "talkagain", number)]]}
    keys = repo_buttons(f"talkrepo:{number}", repos)["inline_keyboard"] if row.get("ask_repo") else []
    keys += [[_button("Web research", "talkweb", number)]] if row["look"] == "web" else []
    keys += [[_button(_cut(f"{DO[item['next']]}: {item['id']} {item['title']}", 48), "card", item["key"])] for item in tasks]
    if row.get("change"):  # The owner wrote this as a reply to the card of an open task.
        keys.append([_button(f"Change {row['about']} with this message", "talkfix", number)])
    elif not row.get("sure"):
        keys.append([_button("Not a question. Make a task", "talktask", number)])
    return {"inline_keyboard": keys}


def go_button(key: str) -> dict:
    return {"inline_keyboard": [[_button("Continue", "go", key)]]}


def repo_list(rows: list[dict]) -> str:
    def line(row: dict) -> str:
        state = "đang ẩn" if row["hidden"] else "tự thêm" if row["found"] else "trong bot.json"
        return f"{row['name']} ({state})\n{row['path']}"
    return "\n\n".join(["Các repo để giao task:", *map(line, rows)])


def help_buttons() -> dict:
    return {"inline_keyboard": [[_button("Forms for requester", "forms", 0)]]}


def repo_list_buttons(rows: list[dict]) -> dict:
    keys = [_button(("Show " if row["hidden"] else "Hide ") + row["name"], "show" if row["hidden"] else "hide", row["name"])
            for row in rows if row["found"]]
    return {"inline_keyboard": [keys[start:start + 2] for start in range(0, len(keys), 2)]}


def _button(text: str, action: str, number: int | str) -> dict:
    return {"text": text, "callback_data": f"{action}:{number}"}


def _shown(text: str) -> int:
    """Return the length after Telegram read the HTML. An address of a link does not count."""
    return len(unescape(re.sub(r"</?\w[^<>]*>", "", text)))


def _fit(make) -> str:
    """Return the longest version of a text that fits in one message."""
    for scale in (1, 0.7, 0.5, 0.3, 0.15, 0.05):
        text = make(scale)
        if _shown(text) <= LIMIT:
            break
    return text


ERRAND_KIND = {"research": "Tìm hiểu", "notion": "Notion"}
ERRAND_STATE = {"running": "ĐANG LÀM", "writing": "ĐANG GHI", "done": "XONG", "failed": "CHƯA XONG",
                "rejected": "ĐÃ BỎ", "replaced": "ĐÃ THAY BẰNG BẢN MỚI"}
SOURCE = {"quoted": "có câu trích khi đọc trang", "opened": "đã đọc trang, không thấy đúng câu trích",
          "listed": "chỉ thấy trong kết quả tìm", "unknown": "KHÔNG xác nhận được nguồn"}
CALL_STATE = {"open": "", "done": "Đã ghi", "failed": "KHÔNG ghi được", "sent": "Đã gửi, chưa rõ kết quả"}


def errand_card(row: dict) -> str:
    """Return the HTML of the card of an errand."""
    return _fit(lambda scale: _errand(row, scale))


def _errand(row: dict, scale: float) -> str:
    state = f"[{ERRAND_STATE[row['state']]}] " if row["state"] in ERRAND_STATE else ""
    lines = [f"<b>{state}{row['id']} · {ERRAND_KIND[row['kind']]}</b>", f"<b>{escape(_cut(row['title'], 120))}</b>"]
    if row.get("error"):
        lines += ["", f"Lỗi: {escape(_cut(row['error'], 400))}"]
    lines += _research(row, scale) if "findings" in row else _notion(row, scale) if "calls" in row else []
    return "\n".join(lines)


def needs_file(row: dict) -> bool:
    """True when the card does not show all text of the changes that the owner must approve."""
    return row["state"] == "waiting" and (notion.long(row["calls"]) or _shown(_errand(row, 1)) > LIMIT)


def _research(row: dict, scale: float) -> list[str]:
    lines = ["", escape(_cut(row["answer"], int(900 * scale)))]
    if row["advice"]:
        lines += ["", f"<b>Nên làm</b>\n{escape(_cut(row['advice'], int(400 * scale)))}"]
    if row["findings"]:
        lines.append("\n<b>Căn cứ</b>")
    for item in row["findings"][:6]:
        site = f"<a href=\"{escape(item['url'])}\">{escape(_site(item['url']))}</a>, " if item["url"] else ""
        lines.append(f"• {escape(_cut(item['claim'], int(220 * scale)))} ({site}{SOURCE[item['source']]})")
    for title, items, count, size in [
        ("Lựa chọn", [f"{item['name']}. Được: {item['good']} Mất: {item['bad']}" for item in row["options"]], 4, 260),
        ("Ngược với kết luận", row["against"], 3, 220), ("Chưa biết", row["unknown"], 3, 200), ("Việc tiếp theo", row["next"], 3, 200),
    ]:
        lines += _list(title, items, count, int(size * scale))
    return lines


def _site(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or url).removeprefix("www.")


def _notion(row: dict, scale: float) -> list[str]:
    lines = []
    for call in row["calls"]:
        what, details = notion.show(call)
        words = notion.place(call) or call["page"]
        page = escape(_cut(words or "Xem trang", max(20, int(80 * scale))))
        page = f"<a href=\"{escape(call['url'])}\">{page}</a>" if call["url"] else page if words else ""
        page = f"Nơi lưu: {page}" if call.get("place") else page
        done = f"[{CALL_STATE[call['state']]}] " if CALL_STATE[call["state"]] else ""
        lines += ["", f"<b>{call['number'] + 1}. {done}{escape(what)}</b>", *([page] if page else [])]
        lines += [f"{'Hiện tại' if call['state'] == 'open' else 'Trước đó'}: {escape(_cut(call['now'], int(200 * scale)))}"] if call["now"] else []
        lines += [escape(_cut(line, int(notion.SHOWN * scale))) for line in details[:int(notion.MOST_LINES * scale) + 1]]
        lines += [f"Lỗi: {escape(_cut(call['result'], 200))}"] if call.get("result") else []
    if row["state"] == "waiting" and (scale < 1 or notion.long(row["calls"])):
        lines += ["", "<b>Nội dung dài hơn thẻ này. Đọc file đi kèm trước khi duyệt.</b>"]
    if row.get("question"):
        way = "bấm nút hoặc reply" if choice_buttons(row) else "reply"
        lines += ["", f"<b>Cần bạn trả lời ({way} vào thẻ này)</b>\n{escape(_cut(row['question'], 600))}"]
    return lines + _list("Cảnh báo", row.get("warnings", []), 4, 160)


def choice_buttons(row: dict) -> list[list[dict]]:
    """Return a button for each page that can answer the question. The last one is for a private page."""
    names = [item["name"] for item in row.get("choices", [])] + (["Private page"] if row.get("ask_place") else [])
    # The end of a path says more than its start.
    return [[_button(name if len(name) <= 48 else "…" + name[-47:], "choose", f"{row['number']}:{index}")] for index, name in enumerate(names)]


def open_buttons(row: dict) -> list[list[dict]]:
    """Return a button that opens each changed page in Notion."""
    links = {}
    for call in row["calls"]:
        if call["state"] == "done" and (link := call.get("made") or call["url"]):
            links.setdefault(link, notion.title(call) if notion.new_pages(call) else call["page"])
    if len(links) == 1:
        return [[{"text": "Open in Notion", "url": link}] for link in links]
    return [[{"text": _cut(f"Open: {name or 'page in Notion'}", 48), "url": link}] for link, name in links.items()]


def errand_buttons(row: dict) -> dict:
    number, keys = row["number"], []
    if row["state"] == "failed":
        keys = [[_button("Try again", "errand", number), _button("Reject", "refuse", number)]]
    elif row["state"] == "waiting":
        if any(call["state"] == "open" for call in row["calls"]):
            keys.append([_button("Approve and write to Notion", "write", number)])
        keys += choice_buttons(row)
        keys.append([_button("Reject", "refuse", number)])
    elif row["state"] == "done" and row["kind"] == "research":
        keys = [[_button("Make code task", "totask", number), _button("Save to Notion", "tonotion", number)]]
        keys += [[_button("Message for requester", "tellerrand", number)]] if row["reply"] else []
    elif row["state"] == "done":
        keys = open_buttons(row)
    return {"inline_keyboard": keys}


# What a session of Claude Code waits for (sessions.py). The buttons are in English, as on the other cards.
SESSION_KIND = {"question": "Claude Code hỏi", "plan": "Kế hoạch chờ bạn duyệt", "permission": "Claude Code xin phép", "report": "Claude Code báo cáo"}
SAID = {("plan", "allow"): "Approve", ("plan", "deny"): "Reject", ("permission", "allow"): "Allow", ("permission", "deny"): "Do not allow"}
SESSION_CLOSED = "Mục này đã được xử lý, hoặc chưa làm được lúc này. Bấm Tasks để xem task."
SESSION_LATE = "Lần gửi trước chưa tới Claude Code. Bạn gửi lại nhé."
SESSION_HOW = {"question": "Muốn trả lời bằng lời của bạn: reply vào tin này.", "plan": "Muốn sửa kế hoạch: reply vào tin này, nói cần đổi gì. Approve cũng bật auto mode cho phiên.",
               "permission": "Muốn từ chối và nói lý do: reply vào tin này.", "report": "Muốn nói tiếp với phiên: reply vào tin này."}
CHECK_STATE = {"runs": "Phiên kiểm tra độc lập đang chạy. Chưa push được cho tới khi nó xong. Muốn duyệt push ngay: trả lời trong phiên, ở mục Code của app Claude.", "passed": "Kiểm tra độc lập: ĐẠT.",
               "failed": "Kiểm tra độc lập: CÓ LỖI.", "error": "Kiểm tra độc lập: không chạy được."}
NOT_CHECKED = "Chưa có kiểm tra độc lập."
NO_COMMIT = "Phiên không báo có commit nào, nên chưa có gì để push."
# The check of a conclusion without a change of code (`verify.DOUBT`).
DOUBT_STATE = {"runs": "Phiên kiểm tra độc lập đang soát lại kết luận.", "passed": "Kiểm tra độc lập: không thấy gì bác bỏ kết luận này.",
               "failed": "Kiểm tra độc lập: KẾT LUẬN CÓ THỂ SAI."}
CHECK_RESULT = {"met": "đạt", "not met": "KHÔNG đạt", "cannot tell": "không rõ"}
LONGEST_SHOWN = 3000  # A longer text also comes as a file.
IS_PUSH = re.compile(r"\bgit\b.*\bpush\b|\bgh\s+pr\s+merge\b", re.DOTALL)


def _ask_of(item: dict) -> dict:
    return item["session"]["ask"]


def _not_confirmed(result: dict) -> str:
    """Return "2 trên 3" when the check found no fault but could not confirm 2 of 3 points. Return "" when all are confirmed."""
    items = result.get("items") or []
    count = sum(one.get("result") != "met" for one in items)
    return f"{count} trên {len(items)}" if count and result.get("state") == "passed" else ""


def check_runs(item: dict) -> bool:
    return (item.get("verify") or {}).get("state") == "runs"


def can_push(item: dict) -> bool:
    """True if the task has a commit that no remote has. Git says this, and not the session (verify.py)."""
    result = item.get("verify")
    return bool(result) and (result.get("commits") or 0) > 0 and not check_runs(item) and item["session"].get("stage") != "plan"


def open_actions(item: dict) -> list[dict]:
    """Return what a person must do before the request is met. The session keeps this list in its record."""
    return (item.get("verify") or {}).get("waits") or []


def can_look_again(item: dict) -> bool:
    """True if something can be open: the record has an action, or the session kept no record."""
    return bool(open_actions(item) or not item.get("verify")) and not item.get("can_check") and not can_push(item) and not check_runs(item) and item["session"].get("stage") != "plan"


def _next_step(item: dict, scale: float) -> list[str]:
    """Return the first lines of a report: what the owner does now, and which button ends the task."""
    if _ask_of(item)["kind"] != "report" or item["session"].get("stage") == "plan" or check_runs(item):
        return []
    result, actions = item.get("verify") or {}, open_actions(item)
    if item.get("can_check") and not result:
        lines = ["<b>Start check</b>", "A separate session compares the current files with the request. It does not push or close the task."]
    elif result.get("state") == "error":
        lines = ["<b>Check stopped</b>", "Read the error below."]
    elif result.get("state") == "failed":
        lines = ["<b>ĐỌC LỖI TRƯỚC</b>", "Kiểm tra độc lập thấy lỗi, xem bên dưới. Reply để nói Claude Code cần làm gì." + (" Chỉ bấm Push nếu bạn chấp nhận lỗi đó." if can_push(item) else "")]
    elif can_push(item):
        lines = ["<b>QUYẾT ĐỊNH PUSH</b>", (f"Kiểm tra độc lập không thấy lỗi, nhưng {open_points} điều kiện chưa xác nhận được. Xem các mục \"không rõ\" bên dưới trước." if (open_points := _not_confirmed(result)) else "Kiểm tra độc lập đã đạt." if result.get("state") == "passed" else "Kiểm tra độc lập không chạy được, bạn đọc kỹ báo cáo.") + (" Xem việc cần người làm bên dưới trước, vì có thể có việc phải làm trước khi push." if actions else "") + " Đồng ý thì bấm Push."]
    elif actions:
        lines = ["<b>VIỆC CẦN LÀM BÂY GIỜ</b>"]
        for number, one in enumerate(actions, 1):
            lines.append(f"{number}. {_action(one, scale)}" + (f"\n<i>Xong khi: {escape(_cut(one['seen'], int(300 * scale)))}</i>" if one.get("seen") else ""))
        lines.append("Làm xong mà hết lỗi: bấm Done. Còn lỗi hoặc chưa chắc: bấm Ask for update, Claude Code xem lại rồi báo bạn còn gì.")
    elif result.get("manual") or _not_confirmed(result):
        lines = ["Review the result below. Select Done only if the request is met."]
    elif result:
        lines = ["<b>XEM KẾT QUẢ RỒI BẤM DONE</b>", "Không còn việc nào mở. Có gì chưa đúng thì reply vào tin này."]
    else:
        lines = ["<b>ĐỌC BÁO CÁO RỒI QUYẾT ĐỊNH</b>", "Phiên này không ghi việc còn mở. Hết lỗi: bấm Done. Còn lỗi hoặc chưa chắc: bấm Ask for update, Claude Code xem lại rồi báo bạn còn gì."]
    if check_key(result):
        lines.append("Select Request changes to return the task to Work.")
    return ["", "<blockquote>" + "\n".join(lines) + "</blockquote>"]


def _action(one: dict, scale: float) -> str:
    return escape(_cut((f"{one['who']}: " if one["who"] else "") + one["what"], int(400 * scale)))


def is_push(item: dict) -> bool:
    ask = _ask_of(item)
    return ask["kind"] == "permission" and bool(IS_PUSH.search(ask["text"]))


def push_waits(item: dict) -> bool:
    """True for a push while the independent check runs. The owner decides after its result."""
    return is_push(item) and check_runs(item)


def session_is_news(item: dict) -> bool:
    """False for an idle session that has nothing to say: after a new start, or while the independent check runs."""
    ask = _ask_of(item)
    return ask["kind"] != "report" or (bool(ask["text"].strip()) and not check_runs(item))


def session_file(item: dict) -> bool:
    return len(_ask_of(item)["text"]) > LONGEST_SHOWN


def session_question(item: dict, given: dict) -> dict:
    """Return the question that the owner answers now."""
    return _ask_of(item)["questions"][len(given)]


def _check_lines(item: dict, scale: float) -> list[str]:
    """Return the result of the independent check. The owner sees it before a push."""
    result = item.get("verify")
    if not (is_push(item) or (_ask_of(item)["kind"] == "report" and item["session"].get("stage") != "plan")):
        return []
    if not result:
        return ["", f"<b>{NOT_CHECKED if is_push(item) else NO_COMMIT}</b>"]
    states = {**CHECK_STATE, **(DOUBT_STATE if result.get("code") is False else {})}
    if open_points := _not_confirmed(result):
        states["passed"] = f"Kiểm tra độc lập: không thấy lỗi, nhưng {open_points} {'điểm' if result.get('code') is False else 'điều kiện'} CHƯA XÁC NHẬN."
    lines = [""]
    # In the other case, the first lines of the card have the actions.
    if (actions := open_actions(item)) and (can_push(item) or is_push(item) or result.get("state") == "failed"):
        lines.append("<b>Việc cần người làm:</b>")
        lines += [f"{number}. {_action(one, scale)}" for number, one in enumerate(actions, 1)]
        lines.append("")
    lines += [f"<b>{states.get(result.get('state'), NOT_CHECKED)}</b>", escape(_cut(result.get("summary") or "", int(1500 * scale)))]
    open_items = [one for one in result.get("items") or [] if one.get("result") != "met"]
    lines += [f"• {CHECK_RESULT.get(one.get('result'), '?')}: {escape(_cut(one.get('text', ''), 160))}" for one in open_items[:6]]
    return lines


def _session_head(item: dict) -> list[str]:
    return [f"<b>{item['id']} · {SESSION_KIND[_ask_of(item)['kind']]}{_repo(item)}</b>", escape(_cut(item.get("title") or "", 120))]


def session_card(item: dict, given: dict, picked: list, late: bool = False) -> str:
    """Return the HTML of the card for one item that a session waits for."""
    ask = _ask_of(item)

    def make(scale: float) -> str:
        lines = _session_head(item) + _next_step(item, scale) + [""]
        if ask["kind"] == "question":
            question, count = session_question(item, given), len(ask["questions"])
            lines.append(f"<b>{f'{len(given) + 1}/{count}. ' if count > 1 else ''}{escape(_cut(question['question'], int(1500 * scale)))}</b>")
            for option in question.get("options") or []:
                lines.append(f"• <b>{escape(_cut(option['label'], 100))}</b>: {escape(_cut(option.get('description') or '', int(300 * scale)))}")
            if question.get("multiSelect"):
                lines.append("Chọn được nhiều mục, rồi bấm OK.")
        elif ask["kind"] == "permission":
            text = _cut(ask["text"], int(LONGEST_SHOWN * scale))
            lines += [f"{escape(ask.get('tool') or '')}: {escape(_cut(ask.get('about') or '', 200))}", f"<pre>{escape(text)}</pre>"]
        else:
            lines.append(escape(_cut(ask["text"], int(LONGEST_SHOWN * scale))))
        if session_file(item):
            lines.append("(Bản đầy đủ trong file ở trên.)" + (f" File thiếu {ask['cut']} ký tự cuối." if ask.get("cut") else ""))
        lines += _check_lines(item, scale) + (["", f"<b>{SESSION_LATE}</b>"] if late else []) + ["", SESSION_HOW[ask["kind"]]]
        return "\n".join(lines)

    return _fit(make)


def session_buttons(name: str, item: dict, given: dict, picked: list) -> dict:
    """Return the buttons. `name` is the id of the item."""
    def key(text: str, data: str) -> dict:
        return {"text": text, "callback_data": f"s:{name}:{data}"}

    ask = _ask_of(item)
    if ask["kind"] == "plan":
        rows = [[key("Approve", "allow"), key("Change", "type")]]
    elif ask["kind"] == "permission":
        rows = [[key("Do not allow", "deny")] + ([] if push_waits(item) else [key("Allow", "allow")])]
    elif ask["kind"] == "report":
        push = [key("Push", "push")] if can_push(item) else [key("Ask for update", "again")] if can_look_again(item) else []
        if item.get("can_check"):
            push = [_button("Run check again" if item.get("verify") else "Start check", "check", item["number"])]
        rows = [] if check_runs(item) else [[key("Answer", "type"), *push], [_button("Done", "done", item["number"])]]
        if token := check_key(item.get("verify") or {}):
            rows.insert(0, [_button("Request changes", "revise", f"{item['number']}:{token}")])
    else:
        question = session_question(item, given)
        many = question.get("multiSelect")
        rows = [[key(("[x] " if at in picked else "") + _cut(option["label"], 60), f"o:{at}")] for at, option in enumerate(question.get("options") or [])]
        rows.append([key("You decide", "decide"), key("Write", "type"), *([key("OK", "ok")] if many and picked else [])])
    return {"inline_keyboard": rows}


def session_closed(item: dict, words: str) -> str:
    """Return the card of an item that ended. `words` is what the owner said here."""
    return "\n".join(_session_head(item) + ["", f"Đã gửi: {escape(_cut(words, 1500))}" if words else "Đã xử lý."])


def session_lost(item: dict, text: str) -> str:
    return "\n".join([f"<b>{item['id']}: Claude Code chưa nhận tin của bạn.</b>", escape(_cut(text.removeprefix("The owner says: "), 1500)), "",
                      "Phiên có thể đã đóng. Mở lại phiên từ thẻ task, rồi tin này tự tới."])
