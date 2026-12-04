from typing import Any

from rest_framework.exceptions import ValidationError


def lookup(items: list[dict], item_id: str, noun: str) -> dict:
    for item in items:
        if item["id"] == item_id:
            return item
    raise ValidationError(f"unknown {noun} {item_id}")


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
