"""Which top-level channel posts, written without tagging the app, are worth a classifier call."""

import re
from typing import Any

UNTAGGED_QUESTION_MIN_CHARS = 12
UNTAGGED_QUESTION_MAX_CHARS = 2000
UNTAGGED_QUESTION_MIN_WORDS = 3
# A message for another bot or a typed Slack command, such as "/remind" or "!deploy".
_COMMAND_PATTERN = re.compile(r"^[/!]\S")
# A tag of a person, a bot or a user group. Slack sends a user mention as a bare id, so a
# tag of another bot (such as a second PostHog app) cannot be told apart from a tag of a person.
# A user mention glued to a ``/`` is a package path such as ``@PostHog/react-native-plugin``, not a tag.
_TAG_PATTERN = re.compile(r"<@[^|>]+(?:\|[^>]*)?>(?!/)|<!subteam\^")


def is_untagged_question_candidate(event: dict[str, Any]) -> bool:
    """Whether a top-level post nobody tagged the app in could be a question for PostHog.

    Text-only checks, because every top-level post in every channel the app is in comes through
    here. The classifier makes the real decision later.
    """
    # ``group`` is a private channel. Group DMs (``mpim``) are private conversations between people.
    if event.get("channel_type") not in ("channel", "group"):
        return False
    text = (event.get("text") or "").strip()
    if not UNTAGGED_QUESTION_MIN_CHARS <= len(text) <= UNTAGGED_QUESTION_MAX_CHARS:
        return False
    if len(text.split()) < UNTAGGED_QUESTION_MIN_WORDS:
        return False
    if _TAG_PATTERN.search(text):
        return False
    return not _COMMAND_PATTERN.match(text)
