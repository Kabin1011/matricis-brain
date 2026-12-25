"""The two forms that the requester fills in: a bug report and a change proposal. Standard library only.

The form is plain text with one label for each field, so it goes through any chat app.
The program reads the labels. No model changes the words, and no model fills an empty field.
The labels are in Vietnamese, the language of the requester.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

BUG, CHANGE = "bug", "change"
HEADER = {BUG: "BÁO LỖI", CHANGE: "ĐỀ XUẤT THAY ĐỔI"}
EMPTY = {"", "-", "...", "…"}
IMPORTANT = ("Không dùng được", "Cần ngay")  # These answers of the requester give the task the better model.


class FormError(Exception):
    """The owner must do something different. The text goes to the owner."""


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    hint: str = ""
    required: bool = True
    kind: str = "line"  # line, long, choice, moment or day
    options: tuple[str, ...] = ()  # The choices, or one quick answer for another kind of field.


FIELDS = {
    BUG: (
        Field("summary", "Tóm tắt", "Một câu. Ví dụ: Bấm Lưu nhưng dữ liệu không được lưu"),
        Field("time", "Lúc xảy ra", "Giờ gần đúng cũng được, để tìm đúng đoạn log", kind="moment"),
        Field("place", "Trang hoặc link", "Dán link trên thanh địa chỉ, hoặc ghi tên màn hình"),
        Field("environment", "Môi trường", kind="choice",
              options=("Bản chính thức", "Bản thử", "Máy local", "Không rõ")),
        Field("steps", "Các bước đã làm", "Mỗi dòng một bước, ghi đúng tên nút đã bấm", kind="long"),
        Field("actual", "Kết quả nhìn thấy", "Chép nguyên văn thông báo lỗi nếu có", kind="long"),
        Field("expected", "Kết quả mong đợi", "Đáng lẽ phải thấy gì", kind="long"),
        Field("frequency", "Tần suất", kind="choice",
              options=("Lần nào cũng bị", "Lúc bị lúc không", "Mới bị một lần", "Chưa thử lại")),
        Field("severity", "Mức độ", kind="choice", options=("Không dùng được", "Dùng được nhưng khó", "Lỗi nhỏ")),
        Field("device", "Thiết bị", kind="choice", required=False, options=("Máy tính", "Điện thoại", "Máy tính bảng")),
        Field("browser", "Trình duyệt", kind="choice", required=False,
              options=("Chrome", "Safari", "Edge", "Firefox", "Khác")),
        Field("account", "Tài khoản bị lỗi", "Tên hiển thị hoặc loại tài khoản. Không ghi mật khẩu", False),
        Field("notes", "Ghi chú", required=False, kind="long"),
    ),
    CHANGE: (
        Field("summary", "Tóm tắt", "Một câu. Ví dụ: Thêm nút xuất file ở trang báo cáo"),
        Field("place", "Trang hoặc link", "Phần nào của sản phẩm cần đổi"),
        Field("current", "Hiện tại", "Bây giờ nó hoạt động thế nào", kind="long"),
        Field("wanted", "Muốn đổi thành", "Người dùng sẽ thấy gì, làm được gì", kind="long"),
        Field("reason", "Lý do", "Ai cần, đang vướng chỗ nào", kind="long"),
        Field("done", "Xong khi", "Mỗi dòng một điều có thể kiểm tra", kind="long"),
        Field("keep", "Không đụng tới", "Những phần phải giữ nguyên", kind="long", options=("Không có",)),
        Field("priority", "Ưu tiên", kind="choice", options=("Cần ngay", "Trong tuần này", "Khi nào rảnh")),
        Field("deadline", "Hạn chót", required=False, kind="day"),
        Field("related", "Branch hoặc tài liệu liên quan", required=False),
        Field("notes", "Ghi chú", required=False, kind="long"),
    ),
}


def _plain(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _header(line: str) -> str | None:
    name = _plain(line).strip("[]*#: ")
    return next((kind for kind, title in HEADER.items() if name == _plain(title)), None)


def _read(kind: str, lines: list[str]) -> tuple[dict[str, str], list[str]]:
    """Return the values, and the lines before the first label."""
    names = {_plain(field.label): field for field in FIELDS[kind]}
    found: dict[str, list[str]] = {}
    before, current = [], None
    for line in lines:
        name, colon, value = line.partition(":")
        # The blank form shows "(*)" and the choices after the label. They are not a part of the label.
        name = _plain(re.sub(r"\(\*\)|\[.*?\]", "", name)).strip("*-• ")
        field = names.get(name) if colon and not line.startswith("  ") else None
        if field and field.key not in found:
            current = found[field.key] = [value.strip()]
        elif current is not None:
            current.append(line.strip())
        elif line.strip():
            before.append(line.strip())
    values = {key: "\n".join(text).strip() for key, text in found.items()}
    return {key: text for key, text in values.items() if text not in EMPTY}, before


def parse(text: str) -> tuple[list[dict], str]:
    """Return the forms in a message, and the text that is not in a form."""
    parts: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in unicodedata.normalize("NFC", text).splitlines():
        kind = _header(line)
        if kind:
            parts.append((kind, []))
        else:
            parts[-1][1].append(line)
    rest = [line for line in parts[0][1] if line.strip()]
    found = []
    for kind, lines in parts[1:]:
        values, before = _read(kind, lines)
        rest += before
        if values:  # A blank form is not a request.
            found.append({"kind": kind, "values": values})
    return found, "\n".join(rest)


def fill(form: dict, text: str) -> dict | None:
    """Put the labelled lines of an answer in a form. Return None when the answer has no label."""
    lines = [line for line in unicodedata.normalize("NFC", text).splitlines() if not _header(line)]
    values, _ = _read(form["kind"], lines)
    return {"kind": form["kind"], "values": {**form["values"], **values}} if values else None


def missing(form: dict) -> list[Field]:
    return [field for field in FIELDS[form["kind"]] if field.required and field.key not in form["values"]]


def write(form: dict) -> str:
    """Return the filled fields as text, in the order of the form."""
    return "\n".join(f"{field.label}: {form['values'][field.key]}"
                     for field in FIELDS[form["kind"]] if field.key in form["values"])


def blank(kind: str) -> str:
    """Return the empty form as text, for a requester who does not open the page."""
    lines = [f"[{HEADER[kind]}]"]
    for field in FIELDS[kind]:
        choices = f" [{' / '.join(field.options)}]" if field.kind == "choice" else ""
        lines.append(f"{field.label}{' (*)' if field.required else ''}{choices}:")
    return "\n".join(lines)


def draft(form: dict, evidence: str) -> dict:
    """Make a draft from a form. The words stay as the requester wrote them."""
    values = form["values"]
    bug = form["kind"] == BUG
    done = values.get("expected" if bug else "done", "")
    why = [values.get(key, "") for key in (("severity", "frequency") if bug else ("reason",))]
    return {
        "title": values.get("summary", HEADER[form["kind"]]), "type": form["kind"], "what": write(form),
        "why": ". ".join(text for text in why if text) or "Not stated.",
        "done_when": [line for line in done.splitlines() if line.strip()],
        "important": values.get("severity" if bug else "priority") in IMPORTANT,
        "evidence": [evidence], "assumptions": [], "form": form, "missing": [field.label for field in missing(form)],
        "questions": [{"text": f"{field.label}:", "blocking": True} for field in missing(form)],
    }


def page() -> str:
    """Return the web page of the forms. The page and the program use the same fields."""
    data = {kind: {"header": HEADER[kind], "fields": [
        {"key": f.key, "label": f.label, "hint": f.hint, "required": f.required, "kind": f.kind, "options": f.options}
        for f in fields]} for kind, fields in FIELDS.items()}
    template = Path(__file__).with_name("form.html").read_text(encoding="utf-8")
    return template.replace("/*FORMS*/null", json.dumps(data, ensure_ascii=False))
