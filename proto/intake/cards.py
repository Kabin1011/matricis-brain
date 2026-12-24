"""Text that the owner reads on the phone. The sentences are in Vietnamese, the language of the owner.

The commands, their descriptions and the names of the buttons are in Simplified Technical English (D-035).
The task text stays in English. The owner approves the exact words that the agent gets later.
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

LIMIT = 4096  # Telegram limit for one message, after the HTML is parsed.
STATE = {"approved": "ĐÃ DUYỆT", "rejected": "ĐÃ BỎ", "replaced": "ĐÃ THAY BẰNG BẢN MỚI", "duplicate": "ĐÃ GỘP"}
TYPE = {"bug": "Lỗi", "change": "Thay đổi", "investigate": "Cần điều tra", "question": "Câu hỏi"}

HELP = ("Gửi hoặc chia sẻ tin của sếp vào đây: chữ, ảnh chụp, file chữ. Tôi hỏi ngay các tin đó là việc gì, "
        "và làm khi bạn chọn.\n\n"
        "/tasks: các task đang mở. Bấm một task để duyệt, trả lời câu hỏi của nó, hoặc bỏ.\n"
        "/questions: mọi câu hỏi đang mở, gom thành một danh sách. Có câu trả lời thì gửi lại trong một tin.\n"
        "/ask câu hỏi: hỏi tôi về tiến độ, về một repo, hoặc cách làm một việc. Bạn cũng có thể gõ thẳng câu hỏi. "
        "Tôi trả lời cả khi đang bận, và không sửa gì.\n"
        "/research câu hỏi: tìm hiểu trên web, có nguồn.\n"
        "/notion việc cần đổi: tôi soạn thay đổi, bạn duyệt rồi tôi mới ghi.\n"
        "/forms: hai mẫu để sếp điền (báo lỗi, đề xuất thay đổi).\n"
        "/repos: các repo để giao task, ẩn hoặc hiện.\n"
        "/compare: so lại ngay các task đang mở (tôi cũng tự so khi có task mới).\n\n"
        "Muốn sửa một thẻ: trả lời (reply) vào thẻ, nói cần sửa gì.\n"
        "Tôi chỉ sửa code sau khi bạn duyệt plan, và chỉ ghi vào Notion sau khi bạn duyệt thay đổi.")
# The menu of Telegram.
COMMANDS = (("tasks", "Show the open tasks"), ("questions", "List the open questions of all tasks"), ("ask", "Ask Claude a question"),
            ("research", "Research a question on the web"), ("notion", "Prepare a change in Notion"),
            ("forms", "Get the forms for a requester"), ("repos", "Show or hide repositories"),
            ("compare", "Find tasks that are the same"), ("read", "Read the new messages now"), ("help", "Show the instructions"))
# The names before D-035. They continue to work.
OLD_COMMANDS = {"/viec": "/tasks", "/cho": "/tasks", "/hoi": "/ask", "/tim": "/research", "/mau": "/forms", "/repo": "/repos",
                "/trung": "/compare", "/xong": "/read"}
ERRAND_COMMANDS = {"/research": "research", "/notion": "notion"}
# The two buttons that stay below the text box of Telegram.
SHOW_TASKS, ASK = "Tasks", "Ask Claude"
KEYBOARD = {"keyboard": [[{"text": SHOW_TASKS}, {"text": ASK}]], "resize_keyboard": True, "is_persistent": True}
NEWS = ("Bản mới có thêm hai việc, ở hai nút dưới ô nhập:\n\n"
        "• Tasks: xem các task đang mở. Bấm một task để duyệt, bỏ, hoặc trả lời từng câu hỏi của nó bằng nút.\n"
        "• Ask Claude: hỏi về tiến độ, về code của một repo, hoặc cách làm. Bạn cũng có thể gõ thẳng câu hỏi. Tôi chỉ đọc và trả lời.\n\n"
        "Các lệnh và nút giờ dùng tiếng Anh. Lệnh cũ như /viec vẫn chạy.")
ERRANDS_OF_INBOX = {"web": "research", "notion": "notion"}
ERRAND_HELP = {
    "research": "Gõ câu hỏi ngay sau lệnh. Ví dụ: /research nên dùng Stripe hay Paddle cho SaaS ở Úc?",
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
                     "Nút Try again đọc lại Notion rồi soạn thay đổi mới.")
STEP = {
    "english": "{id}: đang dịch task sang tiếng Anh kỹ thuật (ASD-STE100).",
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
STEP_NAMES = {"intake": "đọc tin", "english": "viết tiếng Anh", "research": "nghiên cứu", "plan": "viết plan", "review": "phản biện plan",
              "build": "sửa code", "verify": "đối chiếu yêu cầu", "browser": "thử trình duyệt",
              "report": "viết báo cáo", "check": "chạy lệnh kiểm tra", "read": "đọc tin", "compare": "so các task",
              "revise": "sửa task", "web": "tìm trên web", "research_web": "tìm trên web", "notion": "soạn thay đổi Notion",
              "write": "ghi vào Notion"}
INBOX = "Tin mới"
HELD = ("{name}: tạm dừng ở bước {step} vì các agent của bước này đều hết hạn mức. "
        "Các bước đã xong được giữ lại. Dự kiến có hạn mức lại lúc {time}, tôi sẽ báo để bạn bấm Continue.")
QUOTA_BACK = "{name}: có thể đã có hạn mức lại. Bấm Continue để chạy tiếp từ bước đang dở."
FAILED_STEP = "{id}: chưa xong vì lỗi: {error}\nBấm lại nút trên thẻ để thử lại."
STOPPED = "{id}: lần làm trước bị ngắt giữa chừng. Bấm lại nút trên thẻ nếu muốn làm lại."
ANSWER_FIRST = "Plan này còn câu hỏi chặn việc. Bấm Answer questions trên thẻ trước."
READING = "Đang đọc {n} tin. Thường mất vài phút."
FAILED = "Chưa đọc được: {error}\nTin vẫn còn trong hộp."
NOTHING = "Không có task nào trong các tin này."
NO_WAITING = "Không có task nào đang mở."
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
                "Nếu đúng là trùng, bấm Reject trên thẻ plan của một trong hai.")
SPLIT = "Đã tách ra thành task riêng."
MOVE_REPO = "{id} thuộc repo nào?"
MOVING = "{id}: đang chuyển sang {repo} và đọc lại code ở đó."
NO_REPO = "Không có repo này trong file bot.json."
NEW_REPOS = "Đã thêm vào danh sách chọn repo, vì bạn đã dùng Claude Code hoặc Codex ở đó:\n{list}\n\nGõ /repos để xem hoặc ẩn."
BAD_SETTINGS = "File bot.json có lỗi, nên tôi vẫn dùng cài đặt cũ: {error}"
ALLOWED = "{repo}: đã cho phép các lệnh. Bấm lại nút Approve plan and build để bắt đầu làm."
REFUSED = {"old_commands": "Các lệnh đã đổi. Mở /repos hoặc bấm lại nút Approve plan and build để xem lệnh mới.",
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
        ("Tôi tự giả định", draft["assumptions"], 3, 160), ("Câu hỏi còn mở", ask, 4, 200),
        ("Cảnh báo", draft.get("warnings", []), 2, 150),
    ]
    if "form" not in draft:
        sections.insert(len(repeats), ("Bạn đã trả lời", [_answers(text) for text in draft.get("notes", [])], 4, 400))
        sections += [("Xong khi", draft["done_when"], 4, 180), ("Sếp nói", row["quotes"], 3, 160)]
    lines = [head, f"<b>{escape(_cut(draft['title'], 120))}</b>", "", escape(_cut(draft["what"], int(size * scale)))]
    for title, items, count, width in sections:
        lines += _list(title, items, count, int(width * scale))
    return "\n".join(lines)


def _answers(note: str) -> str:
    return note.replace("Question: ", "").replace("\nAnswer: ", " Trả lời: ").replace(open_questions.DECIDE_TEXT, "để tôi tự quyết")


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
        keys.append([_button(f"Split {row['id']}", "split", row["number"])])
    return "\n".join(lines), {"inline_keyboard": keys}


def buttons(row: dict) -> dict:
    if row["state"] != "draft":
        return {"inline_keyboard": []}
    number = row["number"]
    keys = [[_button("Reject", "reject", number)], []]
    if row["draft"]["questions"]:
        keys[1].append(_button("Questions for requester", "ask", row["batch"]))
    if not row["draft"].get("missing"):
        keys[0].insert(0, _button("Save task only", "approve", number))
        keys.insert(0, [_button("Research and plan", "plan", number)])
    if "same" in row["draft"]:
        keys.insert(0, [_button(f"Join to {task_id(row['draft']['same']['number'])}", "join", number)])
    if row.get("can_move"):
        keys[-1].append(_button("Change repository", "repo", number))
    keys = answer_button(f"d{number}", row["draft"]["questions"]) + keys
    return {"inline_keyboard": [line for line in keys if line]}


def button_names(key: str, row: dict) -> list[str]:
    """Return the names of the buttons on the card of a task, a plan or an errand. For `key`, see board.py."""
    keys = {"d": buttons, "p": plan_buttons, "n": errand_buttons}[key[0]](row)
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


TODO = {"answer": "{n} câu hỏi chờ bạn", "approve_task": "chờ bạn duyệt task", "approve_plan": "chờ bạn duyệt plan",
        "push": "làm xong, chờ bạn xem", "approve_errand": "chờ duyệt thay đổi Notion", "retry": "bị lỗi, thử lại được",
        "running": "đang làm", "done": "đã xong"}
# The name of the button in the list says what the owner does next.
DO = {"answer": "Answer", "approve_task": "Decide", "approve_plan": "Approve plan", "push": "See result",
      "approve_errand": "Approve change", "retry": "Try again", "running": "Open", "done": "Open"}
PAGE = 8  # Tasks in one message.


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
        name = "Đang làm" if item["next"] == "running" else "Xong gần đây" if item["next"] == "done" else "Cần bạn"
        if name != group:
            lines += ["", f"{name}:"]
            group = name
        lines.append(f"• {item['id']}, {TODO[item['next']].format(n=item['questions'])}: {_cut(item['title'], 90)}")
    keys = [[_button(_cut(f"{DO[item['next']]}: {item['id']} {item['title']}", 48), "card", item["key"])]
            for item in tasks[page * PAGE:(page + 1) * PAGE]]
    count = sum(item["questions"] for item in tasks if item["key"][0] in "dp" and item["next"] != "done")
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
    item, form = items[index], "plan" not in row and "form" in row["draft"]
    title = row["plan"]["title"] if "plan" in row else row["draft"]["title"]
    text = f"Sếp chưa điền cột: {item['text'].rstrip(':')}" if form else item["text"]
    lines = [f"<b>{row['id']} · Câu {index + 1}/{len(items)}{' · chặn việc' if item['blocking'] else ''}</b>", escape(_cut(title, 120)),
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
        if "plan" in row:
            keys.append([_button("Send answers and update plan", "qsend", key)])
        else:
            keys += [[_button("Send answers, then research and plan", "qplan", key)], [_button("Send answers only", "qsend", key)]]
    if open_questions.REQUESTER in kinds:
        keys.append([_button("Questions for requester", "qcopy", key)])
    keys.append([_button("Back", "q", f"{key}:{len(items) - 1}"), _button("Answers of all tasks", "qreview", 0)])
    return "\n".join(lines), {"inline_keyboard": keys}


ANSWERS_SENT = "{id}: đã nhận câu trả lời, đang cập nhật."
STILL_OPEN = "{id}: đã cập nhật, nhưng còn câu hỏi chặn việc nên tôi chưa lập plan."

# The questions of all tasks together
ONE_REPLY = "Answer in one message"
LIST_END = ("Khi có câu trả lời, bấm nút dưới rồi gõ, dán hoặc forward cả tin vào đây. Không cần theo thứ tự. Gõ tắt cũng được, ví dụ: 1a 2b.\n"
            "Tôi ghép vào từng câu và cho bạn xem lại. Bạn bấm gửi thì các task mới đổi.")
TYPE_ALL = "Gõ, dán hoặc forward tin trả lời vào đây. Một tin trả lời được nhiều câu."
NO_OPEN = "Không task nào có câu hỏi đang mở."
MATCHING = "Đang ghép câu trả lời vào từng câu hỏi."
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
    """Return a mark of the answers on a card. The bot sends only the answers that the owner saw."""
    return mark(repr(sorted((key, sorted((index, item["kind"], item["text"]) for index, item in answers.items()))
                            for key, answers in ready.items())))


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
        if any(key[0] == "d" for key in ready):
            keys.append([_button(f"Send to {where}, then research and plan", "qsendplan", mine)])
        keys.append([_button(f"Send to {where} only", "qsendall", mine)])
        change = [_button(f"Change {item['n']}", "q", f"{item['key']}:{item['index']}") for item in answered[:20]]
        keys += [change[start:start + 4] for start in range(0, len(change), 4)]
    if len(answered) < len(items):
        keys.append([_button(ONE_REPLY, "qall", 0)])
    if unused:
        keys.append([_button("Make a task from the unused part", "talkrest", row["number"])])
    return _fit(text), {"inline_keyboard": keys}


# Questions of the owner to Claude
ASK_HELP = ("Bạn muốn hỏi gì? Gõ câu hỏi vào đây, ví dụ:\n• Task nào nên làm trước?\n• T-0002 đang vướng gì?\n"
            "• Trang Settings của Stride lưu dữ liệu ở đâu?\n• Tuần này repo có gì mới?")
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
    keys = [[_button("Allow these commands", "trust", f"{mark(commands)}:{name}")]] if commands else []
    return {"inline_keyboard": keys}


def repo_list(rows: list[dict]) -> str:
    def line(row: dict) -> str:
        state = "đang ẩn" if row["hidden"] else "tự thêm" if row["found"] else "trong bot.json"
        return f"{row['name']} ({state})\n{row['path']}"
    return "\n\n".join(["Các repo để giao task:", *map(line, rows)])


def repo_list_buttons(rows: list[dict]) -> dict:
    keys = [_button(("Show " if row["hidden"] else "Hide ") + row["name"], "show" if row["hidden"] else "hide", row["name"])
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
            keys.append([_button("Approve plan and build", "build", number)])
        keys.append([_button("Reject", "drop", number)])
        if row["plan"]["questions"]:
            keys[-1].append(_button("Questions for requester", "askplan", number))
        keys = answer_button(f"p{number}", row["plan"]["questions"]) + keys
    elif row["state"] == "built" and row.get("result"):
        keys = [[_button("Open draft pull request", "pr", number)],
                [_button("Push branch only", "push", number), _button("Reject", "drop", number)]]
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
    keys = [[{"text": "Open on GitHub", "url": link}]] if link.startswith("https://") else []
    if ((row.get("result") or {}).get("summary") or {}).get("reply"):
        keys.append([_button("Message for requester", "tell", row["number"])])
    return {"inline_keyboard": [*keys, [_button("Update Notion", "taskdone", row["number"])]]}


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
    # The report is in English for the app. The phone gets the words for the owner. An old report has one language.
    verdict, summary = result.get("verification"), result.get("summary")
    summary = (summary or {}).get("owner") or summary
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
