"""The two forms that the requester fills in: a bug report and a change proposal. Standard library only.

The form is plain text with one label for each field, so it goes through any chat app.
The program reads the labels. No model changes the words, and no model fills an empty field.
forms.json has the fields. The web page and the Matricis app use the same file and the same code (form.js).
The labels are in Simplified Technical English. The program also reads the Vietnamese labels of an older form.
"""
from __future__ import annotations

import io
import json
import re
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

BUG, CHANGE = "bug", "change"
EMPTY = {"", "-", "...", "…"}
PAGE_URL = "https://kabin1011.github.io/matricis-brain/"  # The workflow forms-page.yml puts the page there.
# The address of proto/receiver. It is not a secret. When it is empty, the page has no "Submit".
RECEIVER = "https://matricis-forms.matricis-forms-deploy.workers.dev"
MOST_BYTES = 20_000_000  # The bot can get a file of this size from Telegram.
IMPORTANT = ("I cannot use it", "Immediately", "Không dùng được", "Cần ngay")  # These answers of the requester give the task the better model.


class FormError(Exception):
    """The owner must do something different. The text goes to the owner."""


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    old: str  # The Vietnamese label of an older form.
    hint: str = ""
    required: bool = True
    kind: str = "line"  # line, long, choice, moment, day or files (a text with links, and files)
    options: tuple[str, ...] = ()  # The choices, or one quick answer for another kind of field.


FORMS = json.loads(Path(__file__).with_name("forms.json").read_text(encoding="utf-8"))
HEADER = {kind: form["header"] for kind, form in FORMS.items()}
FIELDS = {kind: tuple(Field(**dict(field, options=tuple(field["options"]))) for field in form["fields"]) for kind, form in FORMS.items()}


def _plain(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _header(line: str) -> str | None:
    name = _plain(line).strip("[]*#: ")
    return next((kind for kind, form in FORMS.items() if name in (_plain(form["header"]), _plain(form["old"]))), None)


def _read(kind: str, lines: list[str]) -> tuple[dict[str, str], list[str]]:
    """Return the values, and the lines before the first label."""
    names = {_plain(label): field for field in FIELDS[kind] for label in (field.label, field.old)}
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


def unpack(data: bytes) -> tuple[str, list[tuple[str, bytes]]] | None:
    """Return the form and the files in a ZIP file from the page. Return None for all other files.

    The page puts the form first and does not compress. So the size of the content can be checked before it is read.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            entries = package.infolist()
            if not entries or sum(entry.file_size for entry in entries) > MOST_BYTES:
                return None
            text = package.read(entries[0]).decode("utf-8")
            if not parse(text)[0]:
                return None
            return text, [(entry.filename.rpartition("/")[2], package.read(entry)) for entry in entries[1:] if not entry.is_dir()]
    except (zipfile.BadZipFile, UnicodeDecodeError, RuntimeError, NotImplementedError, EOFError, zlib.error):
        return None  # A damaged file, or one with a password.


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


FILE, LINK = "File: ", re.compile(r"https?://\S+")


def _names(text: str) -> tuple[list[str], list[str]]:
    """Return the lines that a person wrote, and the lines with only a link or the name of a file."""
    lines = text.splitlines()
    exact = [line for line in lines if line.startswith(FILE) or LINK.fullmatch(line.strip())]
    return [line for line in lines if line not in exact], exact


def typed(form: dict) -> dict[str, str]:
    """Return the values that a person typed. A choice, a time, a link and the name of a file need no translation."""
    found = {field.key: "\n".join(_names(form["values"].get(field.key, ""))[0]) for field in FIELDS[form["kind"]]
             if field.kind not in ("moment", "day") and form["values"].get(field.key) not in field.options}
    return {key: text for key, text in found.items() if text.strip()}


def set_english(form: dict, texts: dict[str, str]) -> dict:
    """Put the translation of typed values beside the words of the requester."""
    return dict(form, english={key: "\n".join([text, *_names(form["values"][key])[1]]) for key, text in texts.items()})


def draft(form: dict, evidence: str) -> dict:
    """Make a draft from a form, with the English text of each value that has one."""
    values = {**form["values"], **form.get("english", {})}
    bug = form["kind"] == BUG
    done = values.get("expected" if bug else "done", "")
    why = [values.get(key, "") for key in (("severity", "frequency") if bug else ("reason",))]
    return {
        "title": values.get("summary", HEADER[form["kind"]]), "type": form["kind"], "what": write(dict(form, values=values)),
        "why": ". ".join(text for text in why if text) or "Not stated.",
        "done_when": [line for line in done.splitlines() if line.strip()],
        "important": form["values"].get("severity" if bug else "priority") in IMPORTANT,
        "evidence": [evidence], "assumptions": [], "form": form, "missing": [field.label for field in missing(form)],
        "questions": [{"text": f"{field.label}:", "blocking": True} for field in missing(form)],
    }


def page() -> str:
    """Return the web page of the forms. The page and the program use the same fields."""
    folder = Path(__file__).parent
    text = (folder / "form.html").read_text(encoding="utf-8")
    text = text.replace("/*FORMS*/null", json.dumps(FORMS, ensure_ascii=False))
    text = text.replace('/*RECEIVER*/""', json.dumps(RECEIVER))
    return text.replace("/*FORMJS*/", (folder / "form.js").read_text(encoding="utf-8"))
