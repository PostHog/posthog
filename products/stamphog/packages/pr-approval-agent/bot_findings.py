"""The line a refusal adds when it rests on a reviewer bot's finding that the author may settle."""

import re
from collections.abc import Iterable

BOT_FINDING_HINT = "If a reviewer bot's finding is wrong, reply in its thread to say why and resolve the thread."

_UNSETTLEABLE_FINDING = re.compile(
    r"secur|\bauth\b|authent|authori[sz]|permission|credential|secret|token|inject|exposure|leak"
    r"|data[- ]loss|lose data|delet|corrupt|migrat",
    re.IGNORECASE,
)


def bot_finding_hint(concerns: Iterable[str], review_comments: Iterable[dict]) -> str | None:
    bots = {_handle(c["user"]) for c in review_comments if c.get("is_bot") and not c.get("is_resolved")}
    cited = [concern for concern in concerns if any(_cites(concern, bot) for bot in bots)]
    if not cited or any(_UNSETTLEABLE_FINDING.search(concern) for concern in cited):
        return None
    return BOT_FINDING_HINT


def _handle(login: str) -> str:
    return login.lower().removesuffix("[bot]")


def _cites(concern: str, bot: str) -> bool:
    return re.search(rf"(?<![\w/-])@?{re.escape(bot)}(?:\[bot\])?(?![\w/-])", concern, re.IGNORECASE) is not None
