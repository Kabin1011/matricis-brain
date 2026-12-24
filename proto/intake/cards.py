"""Text that the owner reads on the phone. The labels are in Vietnamese, the language of the owner.

The task text stays in English. The owner approves the exact words that the agent gets later.
"""
from __future__ import annotations

import hashlib
from html import escape

LIMIT = 4096  # Telegram limit for one message, after the HTML is parsed.
STATE = {"approved": "ĐÃ DUYỆT", "rejected": "ĐÃ BỎ", "replaced": "ĐÃ THAY BẰNG BẢN MỚI", "duplicate": "ĐÃ GỘP"}
TYPE = {"bug": "Lỗi", "change": "Thay đổi", "investigate": "Cần điều tra", "question": "Câu hỏi"}

HELP = ("Gửi hoặc chia sẻ tin nhắn, ảnh chụp chat vào đây. Tôi đọc sau khi bạn ngừng gửi một lúc, "
        "hoặc ngay khi bạn gõ /xong.\n/repo: các repo để giao task, ẩn hoặc hiện.\n/mau: hai mẫu để sếp điền (báo lỗi, đề xuất thay đổi).\n"
        "/cho: các task đang chờ duyệt.\n"
        "/trung: so lại ngay các task đang mở (tôi cũng tự so khi có task mới).\n"
        "Muốn sửa một task hoặc một plan: trả lời (reply) vào thẻ của nó.\n"
        "Tôi chỉ sửa code sau khi bạn bấm duyệt plan.")
STEP = {
    "research": "{id}: đang nghiên cứu code. Chưa sửa gì.",
    "plan": "{id}: đang viết spec và plan. Chưa sửa gì.",
    "review": "{id}: đang phản biện plan để tìm lỗi. Chưa sửa gì.",
    "build": "{id}: đang làm theo plan trên branch riêng.",
    "check": "{id}: đang chạy các lệnh kiểm tra.",
    "verify": "{id}: đang cho agent khác đối chiếu code với từng yêu cầu.",
    "browser": "{id}: đang dùng thử phần vừa sửa trên trình duyệt.",
    "report": "{id}: đang viết báo cáo.",
}
STEP_NAMES = {"intake": "đọc tin", "research": "nghiên cứu", "plan": "viết plan", "review": "phản biện plan",
              "build": "sửa code", "verify": "đối chiếu yêu cầu", "browser": "thử trình duyệt",
              "report": "viết báo cáo"}
INBOX = "Tin mới"
HELD = ("{name}: tạm dừng ở bước {step} vì các agent của bước này đều hết hạn mức. "
        "Các bước đã xong được giữ lại. Dự kiến có hạn mức lại lúc {time}, tôi sẽ báo để bạn bấm chạy tiếp.")
QUOTA_BACK = "{name}: có thể đã có hạn mức lại. Bấm để chạy tiếp từ bước đang dở."
FAILED_STEP = "{id}: chưa xong vì lỗi: {error}\nBấm lại nút trên thẻ để thử lại."
STOPPED = "{id}: lần làm trước bị ngắt giữa chừng. Bấm lại nút trên thẻ nếu muốn làm lại."
ANSWER_FIRST = "Plan này còn câu hỏi chặn việc. Trả lời (reply) vào thẻ trước."
PUSHED = "{id}: đã đẩy branch {branch} lên GitHub. Chưa mở pull request, chưa merge."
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


COMPARING = "Đang so các task đang mở với nhau. Thường mất dưới một phút."
NO_REPEATS = "Không thấy task nào trùng nhau."
JOINED = "Đã gộp vì trùng yêu cầu:"
JOIN_CLOSED = "Một trong hai task đã được xử lý trước đó, nên không gộp được."
BOTH_STARTED = ("{key} và {first} có vẻ trùng nhau, nhưng cả hai đã có plan nên tôi không gộp.\nVì sao: {reason}\n"
                "Nếu đúng là trùng, bấm Bỏ trên thẻ plan của một trong hai.")
SPLIT = "Đã tách ra thành task riêng."
ASK_REPO = "{n} tin này thuộc repo nào? Tôi đọc sau khi bạn chọn."
MOVE_REPO = "{id} thuộc repo nào?"
MOVING = "{id}: đang chuyển sang {repo} và đọc lại code ở đó."
NO_REPO = "Không có repo này trong file bot.json."
NEW_REPOS = "Đã thêm vào danh sách chọn repo, vì bạn đã dùng Claude Code hoặc Codex ở đó:\n{list}\n\nGõ /repo để xem hoặc ẩn."
BAD_SETTINGS = "File bot.json có lỗi, nên tôi vẫn dùng cài đặt cũ: {error}"
ALLOWED = "{repo}: đã cho phép các lệnh. Bấm lại nút duyệt plan để bắt đầu làm."
REFUSED = {"old_commands": "Các lệnh đã đổi. Mở /repo hoặc bấm lại nút duyệt plan để xem lệnh mới.",
           "no_repo": NO_REPO, "closed": CLOSED, "missing": MISSING, "answer_first": ANSWER_FIRST, "join_closed": JOIN_CLOSED}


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
    return _fit(lambda scale: _card(row, scale))


def _repo(source: dict) -> str:
    return f" · {escape(source['repo'])}" if source.get("repo") else ""


def _card(row: dict, scale: float) -> str:
    draft = row["draft"]
    head = f"<b>{row['id']} · {TYPE[draft['type']]} · cỡ {draft.get('size', '?')}{_repo(draft)}</b>"
    if row["state"] in STATE:
        head = f"<b>[{STATE[row['state']]}]</b> {head}"
    where = [f"{place['path']}{':' + str(place['line']) if place['line'] else ''}" for place in draft.get("where", [])]
    ask = [("(chặn việc) " if item["blocking"] else "") + item["text"] for item in draft["questions"]]
    same = draft.get("same")
    repeats = [("Có thể trùng", [f"{task_id(same['number'])}: {same['reason']}"], 1, 300)] if same and row["state"] == "draft" else []
    repeats.append(("Đã được nhắc lại", [": ".join([item["id"], "; ".join(item["draft"]["same"]["adds"]) or "không có gì mới"])
                                         for item in row.get("repeats", [])], 4, 260))
    if "form" in draft:
        # The form text shows the reason, the wanted result and the exact words already.
        ask = [item["text"] for item in draft["questions"][len(draft["missing"]):]]
        sections = repeats + [("Còn thiếu, chưa duyệt được", draft["missing"], 13, 80), ("Bạn ghi thêm", draft.get("notes", []), 4, 300)]
        size = 1800
    else:
        sections, size = repeats + [("Vì sao", [draft["why"]], 1, 250)], 600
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


def task_id(number: int) -> str:
    return f"T-{number:04d}"


def joined(rows: list[dict], firsts: dict[int, dict]) -> tuple[str, dict]:
    """Return one message about all joined tasks, with a button to split each of them."""
    lines, keys = [JOINED], []
    for row in rows:
        same = row["draft"]["same"]
        first = firsts[same["number"]]
        lines += ["", f"{row['id']} vào {first['id']}: {_cut(first['draft']['title'], 90)}",
                  f"Vì sao: {_cut(same['reason'], 200)}",
                  f"Thông tin mới: {_cut('; '.join(same['adds']), 300)}" if same["adds"] else "Không có thông tin mới."]
        if first["state"] == "approved" and same["adds"]:
            lines.append(f"{first['id']} đã có plan. Trả lời (reply) vào thẻ plan nếu muốn thêm thông tin này.")
        keys.append([_button(f"Tách {row['id']} ra", "split", row["number"])])
    return "\n".join(lines), {"inline_keyboard": keys}


def buttons(row: dict) -> dict:
    if row["state"] != "draft":
        return {"inline_keyboard": []}
    number = row["number"]
    keys = [[_button("Bỏ", "reject", number)], [_button("Câu hỏi cho sếp", "ask", row["batch"])]]
    if not row["draft"].get("missing"):
        keys[0].insert(0, _button("Chỉ lưu task", "approve", number))
        keys.insert(0, [_button("Làm theo RPI: nghiên cứu và lập plan", "plan", number)])
    if "same" in row["draft"]:
        keys.insert(0, [_button(f"Gộp vào {task_id(row['draft']['same']['number'])}", "join", number)])
    if row.get("can_move"):
        keys[-1].append(_button("Đổi repo", "repo", number))
    return {"inline_keyboard": keys}


def repo_buttons(action: str, names: list[str]) -> dict:
    """Return one button for each repository. `action` is "inbox", or "move" with the number of a draft."""
    keys = [_button(name, action, name) for name in names]
    return {"inline_keyboard": [keys[start:start + 2] for start in range(0, len(keys), 2)]}


def go_button(key: str) -> dict:
    return {"inline_keyboard": [[_button("Chạy tiếp", "go", key)]]}


def agents(stats: list[dict]) -> str:
    """Return the agent of each step, in the order of the first call."""
    names: dict[str, list[str]] = {}
    for item in stats:
        if item.get("agent"):
            names.setdefault(STEP_NAMES.get(item["step"].partition(" ")[0], item["step"]), []).append(item["agent"])
    return ", ".join(f"{step}: {' và '.join(dict.fromkeys(who))}" for step, who in names.items())


def mark(commands: str) -> str:
    """Return a short mark of a text. A button has no room for the text itself."""
    return hashlib.sha256(commands.encode()).hexdigest()[:8]


def allow(name: str, commands: str) -> str:
    if not commands:
        return (f"{name}: tôi không tìm thấy lệnh kiểm tra nào, nên chưa sửa code được. "
                "Thêm repo này vào bot.json cùng lệnh kiểm tra, rồi bấm lại.")
    return (f"{name}: lần đầu sửa code ở repo này, tôi cần bạn cho phép các lệnh sau. Chúng chạy trên máy bạn, "
            f"trong một bản sao của repo:\n\n{commands}")


def allow_button(name: str, commands: str) -> dict:
    keys = [[_button("Cho phép các lệnh này", "trust", f"{mark(commands)}:{name}")]] if commands else []
    return {"inline_keyboard": keys}


def repo_list(rows: list[dict]) -> str:
    def line(row: dict) -> str:
        state = "đang ẩn" if row["hidden"] else "tự thêm" if row["found"] else "trong bot.json"
        return f"{row['name']} ({state})\n{row['path']}"
    return "\n\n".join(["Các repo để giao task:", *map(line, rows)])


def repo_list_buttons(rows: list[dict]) -> dict:
    keys = [_button(("Hiện " if row["hidden"] else "Ẩn ") + row["name"], "show" if row["hidden"] else "hide", row["name"])
            for row in rows if row["found"]]
    return {"inline_keyboard": [keys[start:start + 2] for start in range(0, len(keys), 2)]}


def _button(text: str, action: str, number: int | str) -> dict:
    return {"text": text, "callback_data": f"{action}:{number}"}


CAUSE = {"proven_by_code": "Code chứng minh", "possible": "Chưa chứng minh", "ruled_out": "Đã loại"}
PLAN_STATE = {"running": "ĐANG LÀM", "built": "ĐÃ LÀM XONG, CHỜ BẠN XEM", "pushed": "ĐÃ ĐẨY BRANCH",
              "rejected": "ĐÃ BỎ", "replaced": "ĐÃ THAY BẰNG PLAN MỚI"}


def _fit(make) -> str:
    """Return the longest version of a text that fits in one message."""
    for scale in (1, 0.7, 0.5, 0.3, 0.15):
        text = make(scale)
        if len(text) <= LIMIT:
            break
    return text


def plan_card(row: dict) -> str:
    plan, research = row["plan"], row["research"]
    causes = [f"{CAUSE[item['state']]}: {item['cause']}" for item in research["causes"] if item["state"] != "ruled_out"]
    ask = [("(chặn việc) " if item["blocking"] else "") + item["text"] for item in plan["questions"]]
    state = f"[{PLAN_STATE[row['state']]}] " if row["state"] in PLAN_STATE else ""

    def make(scale: float) -> str:
        lines = [f"<b>{state}{row['id']} · Plan · cỡ {plan['size']}{_repo(row)}</b>", f"<b>{escape(_cut(plan['title'], 120))}</b>",
                 f"Branch mới: {escape(row['branch'])}", f"Từ: {escape(row['base'])} ({row['commit'][:8]})",
                 *([escape(agents(row["stats"]))] if agents(row["stats"]) else []), "",
                 escape(_cut(plan["approach"], int(500 * scale)))]
        for title, items, count, size in [
            ("Cần bạn trả lời", ask, 5, 300), ("Nguyên nhân", causes, 3, 220),
            ("Kết quả phải đạt", [f"{item['id']}: {item['text']}" for item in plan["requirements"]], 8, 200),
            ("Các bước", [step["title"] for step in plan["steps"]], 10, 140),
            ("Test", [f"{item['requirement']}: {item['check']}" for item in plan["tests"]], 6, 140),
            ("Phản biện bản đầu, plan này đã sửa theo", [item["problem"] for item in row.get("review", [])
                                                         if item["effect"] != "minor"], 4, 220),
            ("Không đụng tới", plan["not_in_scope"], 4, 120), ("Rủi ro", plan["risks"], 3, 160),
            ("Cảnh báo", row["warnings"], 4, 140),
        ]:
            lines += _list(title, items, count, int(size * scale))
        return "\n".join(lines)
    return _fit(make)


def plan_buttons(row: dict) -> dict:
    number, keys = row["number"], []
    if row["state"] == "waiting":
        if not any(item["blocking"] for item in row["plan"]["questions"]):
            keys.append([_button("Duyệt plan, bắt đầu làm", "build", number)])
        keys.append([_button("Bỏ", "drop", number)])
    elif row["state"] == "built" and row.get("result"):
        keys = [[_button("Đẩy branch lên GitHub", "push", number)], [_button("Bỏ", "drop", number)]]
    return {"inline_keyboard": keys}


USED = {"works": "Chạy đúng", "fails": "KHÔNG CHẠY ĐÚNG", "cannot_tell": "Chưa thử được"}


def pictures(row: dict) -> list[tuple[str, str]]:
    """Return the pictures that show the results in the browser, with a caption."""
    used, found = row["result"].get("browser") or {}, {}
    for item in used.get("results", []):
        if item["state"] != "cannot_tell":
            found.setdefault(item["picture"], []).append(f"{USED[item['state']]}: {item['id']}. {item['evidence']}")
    return [(f"{used['folder']}/{int(number)}.png", f"{row['id']}\n" + "\n".join(lines))
            for number, lines in list(found.items())[:4]]


def result_card(row: dict) -> str:
    """Return the report of a build. The facts come from git and from the checks, not from the model."""
    result = row["result"]
    checks = [("Đạt: " if item["passed"] else "KHÔNG ĐẠT: ") + item["command"]
              + ("" if item["passed"] else "\n" + item["output"][-400:]) for item in result["checks"]]
    steps = [f"Bước {item['number']}: {'làm một phần' if item['state'] == 'partly' else 'chưa làm'}. {item['note']}"
             for item in result["report"]["steps"] if item["state"] != "done"]
    verdict, summary = result.get("verification"), result.get("summary")
    states = {"met": "Đạt", "not_met": "KHÔNG ĐẠT", "cannot_tell": "Chưa rõ"}
    needs = [f"{states[item['state']]}: {item['id']}. {item['evidence']}" for item in (verdict or {}).get("requirements", [])]
    faults = [item["problem"] for item in (verdict or {}).get("problems", []) if item["effect"] != "minor"]
    used = result.get("browser")
    tried = [f"{USED[item['state']]}: {item['id']}. {item['evidence']}" for item in (used or {}).get("results", [])]
    tried += (["Chưa thử được: " + used["error"]] if used["error"] else used["problems"]) if used else []
    head = "đã làm xong" if result["passed"] else "làm rồi nhưng CHƯA ĐẠT"

    def make(scale: float) -> str:
        lines = [f"<b>{row['id']} · {head}</b>", f"Branch: {escape(row['branch'])} ({result['commit'][:8] or 'không có commit'})",
                 *([escape(agents(result["stats"]))] if agents(result["stats"]) else []),
                 "", escape(_cut((summary or {}).get("result") or result["report"]["summary"], int(600 * scale)))]
        for title, items, count, size in [
            ("Bằng chứng", (summary or {}).get("proof", []), 6, 250),
            ("Bạn cần tự xem", (summary or {}).get("look_at", []), 5, 300),
            ("Kiểm tra", checks or ["Chưa chạy lệnh kiểm tra nào."], 8, 500),
            ("Agent khác đối chiếu", needs or ["Chưa đối chiếu với yêu cầu."], 8, 200),
            ("Thử trên trình duyệt", tried, 8, 200),
            ("Lỗi agent khác tìm thấy", faults, 5, 250),
            ("Việc nên giao tiếp", (summary or {}).get("new_tasks", []), 4, 250),
            ("Bước chưa xong", steps, 6, 250), ("Khác với plan", result["report"]["differences"], 5, 250),
            ("File ngoài plan", result["outside_plan"], 8, 150),
            ("Có trong plan nhưng chưa sửa", result["not_touched"], 8, 150), ("File bị xoá", result["deleted"], 8, 150),
            ("Lệnh kiểm tra làm đổi, đã trả lại như cũ", result["changed_by_checks"], 5, 150),
            ("File đã đổi", [f"{state} {path}" for state, path in result["files"]], 12, 150),
            ("Chưa được kiểm tra", result["report"]["not_checked"], 4, 200),
        ]:
            lines += _list(title, items, count, int(size * scale))
        return "\n".join(lines)
    return _fit(make)
