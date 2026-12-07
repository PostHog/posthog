import re
from typing import Any

from rest_framework.exceptions import APIException, ValidationError

ALREADY_DONE = "This change was already made. Reload to see it."
CHANGED = "This item changed since you opened it. Reload and try again."
NOT_OFFERED = "This choice is no longer offered. Reload and choose again."
TASK_MOVED = "This task moved since you opened it. Reload and try again."
_NOUNS = {"thread": "item"}
QUESTION_MAX_LENGTH = 200
SENTENCE_END = re.compile(r"""[.?!][*_"'”’)\]]*(?=\s|$)""")


def split_question(text: str, details: str = "") -> tuple[str, str]:
    text = text.strip()
    sentence = SENTENCE_END.search(text)
    if sentence and sentence.end() <= QUESTION_MAX_LENGTH:
        end = sentence.end()
        suffix = ""
    elif 0 < (line_end := text.find("\n")) <= QUESTION_MAX_LENGTH:
        end = line_end
        suffix = ""
    elif len(text) > QUESTION_MAX_LENGTH:
        end = text.rfind(" ", 0, QUESTION_MAX_LENGTH)
        if end <= 0:
            end = QUESTION_MAX_LENGTH - 1
        suffix = "…"
    else:
        end = len(text)
        suffix = ""
    question = " ".join(text[:end].split()) + suffix
    body = "\n\n".join(part for part in (text[end:].strip(), details.strip()) if part)
    return question, body


def lookup(items: list[dict], item_id: str, noun: str) -> dict:
    for item in items:
        if item["id"] == item_id:
            return item
    raise ValidationError(f"This {_NOUNS.get(noun, noun)} no longer exists. Reload and try again.")


def error_text(error: APIException) -> str:
    def flatten(detail: Any) -> list[str]:
        if isinstance(detail, dict):
            return [text for value in detail.values() for text in flatten(value)]
        if isinstance(detail, list):
            return [text for value in detail for text in flatten(value)]
        return [str(detail)]

    return " ".join(flatten(error.detail))


def record(state: dict, now: str, actor: Any, subject: Any, text: str, kinds: list) -> None:
    state["activity"].append({"at": now, "actor": actor, "subject": subject, "text": text})
    history = state["history"]
    for kind in kinds:
        history.append({"seq": len(history) + 1, "at": now, "kind": kind})


def title_line(text: str) -> str:
    line = next((line.strip() for line in text.split("\n") if line.strip()), "")
    title = line.lstrip("#-*> ").replace("**", "").replace("`", "")
    if len(title) <= 100:
        return title
    return title[:100].rsplit(" ", 1)[0].rstrip(",;:. ") + "…"
