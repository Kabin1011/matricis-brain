"""Text that the owner reads on the phone. The labels are in Vietnamese, the language of the owner.

The task text stays in English. The owner approves the exact words that the agent gets later.
"""
from __future__ import annotations

from html import escape

LIMIT = 4096  # Telegram limit for one message, after the HTML is parsed.
STATE = {"approved": "ĐÃ DUYỆT", "rejected": "ĐÃ BỎ", "replaced": "ĐÃ THAY BẰNG BẢN MỚI"}
TYPE = {"bug": "Lỗi", "change": "Thay đổi", "investigate": "Cần điều tra", "question": "Câu hỏi"}

HELP = ("Gửi hoặc chia sẻ tin nhắn, ảnh chụp chat vào đây. Tôi đọc sau khi bạn ngừng gửi một lúc, "
        "hoặc ngay khi bạn gõ /xong.\n/mau: hai mẫu để sếp điền (báo lỗi, đề xuất thay đổi).\n"
        "/cho: các task đang chờ duyệt.\n"
        "Muốn sửa một task: trả lời (reply) vào thẻ của nó.")
READING = "Đang đọc {n} tin. Thường mất vài phút."
FAILED = "Chưa đọc được: {error}\nTin vẫn còn trong hộp. Gõ /xong để thử lại."
NOTHING = "Không có task nào trong các tin này."
NO_WAITING = "Không có task nào đang chờ duyệt."
CLOSED = "Task này đã được xử lý trước đó."
REVISING = "Đang sửa {id} theo ý bạn."
ASK_BOSS = "Câu hỏi để gửi lại sếp (nhấn giữ để copy):"
FORM_LINK = "Gửi link này cho sếp, chọn loại rồi điền:\n{url}\n\nNếu sếp không muốn mở link, gửi một trong hai mẫu dưới."
FORM_TEXT = "Gửi một trong hai mẫu dưới cho sếp. Cột có (*) là bắt buộc."
MISSING = "Còn thiếu cột, nên chưa duyệt được. Trả lời thẻ này theo dạng \"Tên cột: nội dung\"."
NO_QUESTIONS = "Không có câu hỏi nào."
CHECK = "Cần bạn xem lại:"


def _cut(text: str, size: int) -> str:
    return text if len(text) <= size else text[:size - 1].rstrip() + "…"


def _list(title: str, items: list[str], count: int, size: int) -> list[str]:
    if not items:
        return []
    lines = [f"\n<b>{title}</b>"] + [f"• {escape(_cut(item, size))}" for item in items[:count]]
    if len(items) > count:
        lines.append(f"(còn {len(items) - count} mục, xem đủ trong file task)")
    return lines


def card(row: dict) -> str:
    """Return the HTML of one card. It uses the longest texts that fit in one message."""
    for scale in (1, 0.7, 0.5, 0.3):
        text = _card(row, scale)
        if len(text) <= LIMIT:
            break
    return text


def _card(row: dict, scale: float) -> str:
    draft = row["draft"]
    head = f"<b>{row['id']} · {TYPE[draft['type']]} · cỡ {draft.get('size', '?')}</b>"
    if row["state"] in STATE:
        head = f"<b>[{STATE[row['state']]}]</b> {head}"
    where = [f"{place['path']}{':' + str(place['line']) if place['line'] else ''}" for place in draft.get("where", [])]
    ask = [("(chặn việc) " if item["blocking"] else "") + item["text"] for item in draft["questions"]]
    if "form" in draft:
        # The form text shows the reason, the wanted result and the exact words already.
        ask = [item["text"] for item in draft["questions"][len(draft["missing"]):]]
        sections = [("Còn thiếu, chưa duyệt được", draft["missing"], 13, 80)]
        size = 1800
    else:
        sections, size = [("Vì sao", [draft["why"]], 1, 250)], 600
    sections += [
        ("Thấy trong code", draft.get("findings", []), 3, 260),
        ("Nghi vấn, chưa kiểm chứng", draft.get("suspects", []), 3, 260), ("Ở đâu", where, 4, 120),
        ("Tôi tự giả định", draft["assumptions"], 3, 160), ("Cần hỏi", ask, 3, 200),
        ("Cảnh báo", draft.get("warnings", []), 2, 150),
    ]
    if "form" not in draft:
        sections += [("Xong khi", draft["done_when"], 4, 180), ("Sếp nói", row["quotes"], 3, 160)]
    lines = [head, f"<b>{escape(_cut(draft['title'], 120))}</b>", "", escape(_cut(draft["what"], int(size * scale)))]
    for title, items, count, width in sections:
        lines += _list(title, items, count, int(width * scale))
    return "\n".join(lines)


def buttons(row: dict) -> dict:
    if row["state"] != "draft":
        return {"inline_keyboard": []}
    number = row["number"]
    decide = [{"text": "Duyệt", "callback_data": f"approve:{number}"}, {"text": "Bỏ", "callback_data": f"reject:{number}"}]
    return {"inline_keyboard": [
        decide[1:] if row["draft"].get("missing") else decide,
        [{"text": "Câu hỏi cho sếp", "callback_data": f"ask:{row['batch']}"}],
    ]}
