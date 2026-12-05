import re
from typing import Any

ENFORCED_ACTIONS = (
    "start-follow-up",
    "user-reply",
    "topic-reply",
    "slack-reply",
    "slack-post-general",
    "github-reply",
    "linear-reply",
    "jira-reply",
    "gitlab-reply",
    "posthog-reply",
)
REPLY_ACTION_PATTERN = r"[a-z0-9][a-z0-9_-]{0,69}-reply"
UNSUPPORTED_RULE = "Choose an action that Hogs can enforce."


def enforced_action(kind: object) -> bool:
    return isinstance(kind, str) and (kind in ENFORCED_ACTIONS or re.fullmatch(REPLY_ACTION_PATTERN, kind) is not None)


def enforced_rule(rule: dict[str, Any]) -> bool:
    return any(effect in {"Allow", "Ask", "Deny"} and enforced_action(kind) for effect, kind in rule["effect"].items())
