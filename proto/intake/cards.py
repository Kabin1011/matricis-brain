"""Text that the owner reads on the phone. The labels are in Vietnamese, the language of the owner.

The task text stays in English. The owner approves the exact words that the agent gets later.
"""
from __future__ import annotations

import hashlib
import re
import urllib.parse
from html import escape, unescape

import notion

LIMIT = 4096  # Telegram limit for one message, after the HTML is parsed.
STATE = {"approved": "ĐÃ DUYỆT", "rejected": "ĐÃ BỎ", "replaced": "ĐÃ THAY BẰNG BẢN MỚI", "duplicate": "ĐÃ GỘP"}
TYPE = {"bug": "Lỗi", "change": "Thay đổi", "investigate": "Cần điều tra", "question": "Câu hỏi"}

HELP = ("Gửi hoặc chia sẻ tin của sếp vào đây: chữ, ảnh chụp, file chữ. Tôi hỏi ngay các tin đó là việc gì, "
        "và làm khi bạn chọn.\n\n"
        "/viec: tôi đang làm gì, việc nào chờ bạn. Tôi trả lời ngay cả khi đang bận.\n"
        "/tim câu hỏi: tìm hiểu trên web, có nguồn.\n"
        "/notion việc cần đổi: tôi soạn thay đổi, bạn duyệt rồi tôi mới ghi.\n"
        "/mau: hai mẫu để sếp điền (báo lỗi, đề xuất thay đổi).\n"
        "/repo: các repo để giao task, ẩn hoặc hiện.\n"
        "/trung: so lại ngay các task đang mở (tôi cũng tự so khi có task mới).\n\n"
        "Muốn sửa một thẻ, hoặc trả lời câu hỏi của nó: trả lời (reply) vào thẻ.\n"
        "Tôi chỉ sửa code sau khi bạn duyệt plan, và chỉ ghi vào Notion sau khi bạn duyệt thay đổi.")
# The menu of Telegram.
COMMANDS = (("viec", "Đang làm gì, việc nào chờ tôi"), ("tim", "Tìm hiểu một câu hỏi trên web"),
            ("notion", "Cập nhật Notion, có duyệt trước"), ("mau", "Mẫu báo lỗi và đề xuất cho sếp"),
            ("repo", "Các repo để giao task"), ("trung", "Tìm task trùng nhau"), ("help", "Cách dùng"))
ERRAND_COMMANDS = {"/tim": "research", "/notion": "notion"}
ERRANDS_OF_INBOX = {"web": "research", "notion": "notion"}
ERRAND_HELP = {
    "research": "Gõ câu hỏi ngay sau lệnh. Ví dụ: /tim nên dùng Stripe hay Paddle cho SaaS ở Úc?",
    "notion": ("Gõ việc cần đổi ngay sau lệnh. Ví dụ: /notion chuyển task đăng nhập sang Done\n\n"
               "Tạo trang mới thì nói luôn chỗ lưu. Ví dụ: /notion tạo trang Ghi chú họp trong Sprint. Không nói thì tôi hỏi lại.\n\n"
               "Để tôi khỏi hỏi lại, ghi chú một lần. Ví dụ: /notion nhớ: task của tôi ở database Sprint, người làm là An"),
}
REMEMBERED = "Đã nhớ cho mọi lần cập nhật Notion sau này:\n{note}\n\nGõ /notion nhớ: để xoá."
FORGOTTEN = "Đã xoá ghi chú về Notion."
CANNOT_READ = {
    "voice": "Tôi chưa nghe được tin thoại. Bạn dùng nút micro của bàn phím để đọc thành chữ nhé.",
    "audio": "Tôi chưa nghe được file âm thanh. Bạn gửi nội dung bằng chữ nhé.",
    "video": "Tôi chưa xem được video. Bạn chụp màn hình lúc có lỗi rồi gửi ảnh nhé.",
    "video_note": "Tôi chưa xem được video. Bạn chụp màn hình lúc có lỗi rồi gửi ảnh nhé.",
    "animation": "Tôi chưa xem được ảnh động. Bạn gửi ảnh chụp nhé.",
    "document": "Tôi chưa đọc được loại file này. Tôi đọc được ảnh, và file chữ dưới 200 KB (.txt, .md, .log, .csv, .json).",
    "sticker": "Tôi không đọc sticker.",
    "location": "Tôi không đọc vị trí. Bạn gửi địa chỉ bằng chữ nhé.",
    "contact": "Tôi không đọc danh bạ. Bạn gửi nội dung bằng chữ nhé.",
}
NOT_LOADED = "Tôi không tải được file này từ Telegram (giới hạn là 20 MB). Bạn gửi lại bản nhỏ hơn, hoặc gửi bằng chữ nhé."
PICK = "{n} tin này là việc gì? Tôi làm ngay sau khi bạn chọn."
CLEARED = "Đã bỏ {n} tin, không tạo task."
INTERRUPTED = "Lần làm trước bị ngắt giữa chừng. Chưa có gì thay đổi."
WRITE_INTERRUPTED = ("Bị ngắt trong lúc ghi vào Notion, nên có thể đã ghi một phần. Xem trang trong Notion trước. "
                     "Nút Thử lại đọc lại Notion rồi soạn thay đổi mới.")
STEP = {
    "research": "{id}: đang nghiên cứu code. Chưa sửa gì.",
    "plan": "{id}: đang viết spec và plan. Chưa sửa gì.",
    "review": "{id}: đang phản biện plan để tìm lỗi. Chưa sửa gì.",
    "build": "{id}: đang làm theo plan trên branch riêng.",
    "check": "{id}: đang chạy các lệnh kiểm tra.",
    "verify": "{id}: đang cho agent khác đối chiếu code với từng yêu cầu.",
    "browser": "{id}: đang dùng thử phần vừa sửa trên trình duyệt.",
    "report": "{id}: đang viết báo cáo.",
    "research_web": "{id}: đang tìm và đọc nguồn trên web.",
    "notion": "{id}: đang đọc Notion và soạn thay đổi. Chưa ghi gì.",
    "write": "{id}: đang ghi thay đổi bạn đã duyệt vào Notion.",
}
STEP_NAMES = {"intake": "đọc tin", "research": "nghiên cứu", "plan": "viết plan", "review": "phản biện plan",
              "build": "sửa code", "verify": "đối chiếu yêu cầu", "browser": "thử trình duyệt",
              "report": "viết báo cáo", "check": "chạy lệnh kiểm tra", "read": "đọc tin", "compare": "so các task",
              "revise": "sửa task", "web": "tìm trên web", "research_web": "tìm trên web", "notion": "soạn thay đổi Notion",
              "write": "ghi vào Notion"}
INBOX = "Tin mới"
HELD = ("{name}: tạm dừng ở bước {step} vì các agent của bước này đều hết hạn mức. "
        "Các bước đã xong được giữ lại. Dự kiến có hạn mức lại lúc {time}, tôi sẽ báo để bạn bấm chạy tiếp.")
QUOTA_BACK = "{name}: có thể đã có hạn mức lại. Bấm để chạy tiếp từ bước đang dở."
FAILED_STEP = "{id}: chưa xong vì lỗi: {error}\nBấm lại nút trên thẻ để thử lại."
STOPPED = "{id}: lần làm trước bị ngắt giữa chừng. Bấm lại nút trên thẻ nếu muốn làm lại."
ANSWER_FIRST = "Plan này còn câu hỏi chặn việc. Trả lời (reply) vào thẻ trước."
READING = "Đang đọc {n} tin. Thường mất vài phút."
FAILED = "Chưa đọc được: {error}\nTin vẫn còn trong hộp."
NOTHING = "Không có task nào trong các tin này."
NO_WAITING = "Không có task nào đang chờ duyệt."
CLOSED = "Task này đã được xử lý trước đó."
REVISING = "Đang sửa {id} theo ý bạn."
ASK_BOSS = ("Câu hỏi để gửi lại sếp (chạm để copy). Khi sếp trả lời, gửi câu trả lời vào đây rồi chọn task này:")
TELL_BOSS = "Tin để gửi sếp (chạm để copy):"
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
    keys = [[_button("Bỏ", "reject", number)], []]
    if row["draft"]["questions"]:
        keys[1].append(_button("Câu hỏi cho sếp", "ask", row["batch"]))
    if not row["draft"].get("missing"):
        keys[0].insert(0, _button("Chỉ lưu task", "approve", number))
        keys.insert(0, [_button("Làm theo RPI: nghiên cứu và lập plan", "plan", number)])
    if "same" in row["draft"]:
        keys.insert(0, [_button(f"Gộp vào {task_id(row['draft']['same']['number'])}", "join", number)])
    if row.get("can_move"):
        keys[-1].append(_button("Đổi repo", "repo", number))
    return {"inline_keyboard": [line for line in keys if line]}


def repo_buttons(action: str, names: list[str]) -> dict:
    """Return one button for each repository. `action` is "inbox", or "move" with the number of a draft."""
    keys = [_button(name, action, name) for name in names]
    return {"inline_keyboard": [keys[start:start + 2] for start in range(0, len(keys), 2)]}


def picker(repos: list[str], answers: list[tuple[str, str]]) -> dict:
    """Return the buttons that say what new messages are for. `answers` are the tasks that wait for an answer."""
    keys = repo_buttons("inbox", repos)["inline_keyboard"]
    keys.append([_button("Tìm hiểu trên web", "web", 0), _button("Cập nhật Notion", "notion", 0)])
    keys += [[{"text": _cut(f"Trả lời cho {text}", 60), "callback_data": data}] for data, text in answers]
    return {"inline_keyboard": [*keys, [_button("Bỏ các tin này", "clear", 0)]]}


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


NEXT = {"answer": "chờ câu trả lời", "approve_task": "chờ duyệt task", "approve_plan": "chờ duyệt plan",
        "push": "làm xong, chờ bạn xem", "approve_errand": "chờ duyệt thay đổi Notion"}


def status(work: dict, now: float, waiting: list[dict], held: list[dict], inbox: int) -> tuple[str, dict]:
    """Return what the bot does now and what waits for the owner, with a button for each waiting card."""
    lines = [f"Đang làm: {_step_name(work)}, đã {_minutes(now - work['since'])}." if work else "Tôi đang rảnh."]
    lines += [f"Chờ hạn mức: {entry['task'] or INBOX} ({STEP_NAMES.get(entry['step'], entry['step'])})." for entry in held]
    if inbox:
        lines.append(f"{inbox} tin mới chưa chọn việc.")
    if waiting:
        lines += ["", "Chờ bạn:"] + [f"• {row['id']}, {NEXT[row['next']]}: {_cut(row['title'], 70)}" for row in waiting[:10]]
        lines += [f"(còn {len(waiting) - 10} việc, xem trong app)"] if len(waiting) > 10 else []
    else:
        lines.append(NO_WAITING)
    keys = [{"text": row["id"], "callback_data": row["key"]} for row in waiting[:10]]
    return "\n".join(lines), {"inline_keyboard": [keys[start:start + 3] for start in range(0, len(keys), 3)]}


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
        if row["plan"]["questions"]:
            keys[-1].append(_button("Câu hỏi cho sếp", "askplan", number))
    elif row["state"] == "built" and row.get("result"):
        keys = [[_button("Đẩy code và mở pull request nháp", "pr", number)],
                [_button("Chỉ đẩy branch", "push", number), _button("Bỏ", "drop", number)]]
    return {"inline_keyboard": keys}


def pushed(row: dict, link: str, request: bool, problem: str) -> str:
    """Return the result of a push. `problem` says why there is no pull request."""
    if request:
        return f"{row['id']}: đã đẩy code và mở pull request nháp. Chưa merge.\n{link}"
    lines = [f"{row['id']}: đã đẩy branch {row['branch']} lên GitHub. Chưa mở pull request, chưa merge."]
    if problem:
        lines += [f"Không mở được pull request: {_cut(problem, 300)}"]
        lines += ["Bấm nút dưới để tự mở."] if link else []
    return "\n".join(lines)


def pushed_buttons(row: dict, link: str) -> dict:
    keys = [[{"text": "Mở trên GitHub", "url": link}]] if link.startswith("https://") else []
    if ((row.get("result") or {}).get("summary") or {}).get("reply"):
        keys.append([_button("Tin báo cho sếp", "tell", row["number"])])
    return {"inline_keyboard": [*keys, [_button("Cập nhật Notion", "taskdone", row["number"])]]}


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
    names = [item["name"] for item in row.get("choices", [])] + (["Trang riêng (Private)"] if row.get("ask_place") else [])
    # The end of a path says more than its start.
    return [[_button(name if len(name) <= 48 else "…" + name[-47:], "choose", f"{row['number']}:{index}")] for index, name in enumerate(names)]


def open_buttons(row: dict) -> list[list[dict]]:
    """Return a button that opens each changed page in Notion."""
    links = {}
    for call in row["calls"]:
        if call["state"] == "done" and (link := call.get("made") or call["url"]):
            links.setdefault(link, notion.title(call) if notion.new_pages(call) else call["page"])
    if len(links) == 1:
        return [[{"text": "Mở trong Notion", "url": link}] for link in links]
    return [[{"text": _cut(f"Mở: {name or 'trang trong Notion'}", 48), "url": link}] for link, name in links.items()]


def errand_buttons(row: dict) -> dict:
    number, keys = row["number"], []
    if row["state"] == "failed":
        keys = [[_button("Thử lại", "errand", number), _button("Bỏ", "refuse", number)]]
    elif row["state"] == "waiting":
        if any(call["state"] == "open" for call in row["calls"]):
            keys.append([_button("Duyệt, ghi vào Notion", "write", number)])
        keys += choice_buttons(row)
        keys.append([_button("Bỏ", "refuse", number)])
    elif row["state"] == "done" and row["kind"] == "research":
        keys = [[_button("Tạo task code", "totask", number), _button("Lưu vào Notion", "tonotion", number)]]
        keys += [[_button("Câu trả lời cho sếp", "tellerrand", number)]] if row["reply"] else []
    elif row["state"] == "done":
        keys = open_buttons(row)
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
