import re
from typing import Any

POSTHOG_ACCESS_PREFIX = "posthog-access:"
POSTHOG_WRITE_AREAS = {
    "feature_flags": ("Feature flags", ("feature_flag:write",)),
    "experiments": ("Experiments", ("experiment:write", "experiment_holdout:write", "experiment_saved_metric:write")),
    "dashboards": ("Dashboards", ("dashboard:write",)),
    "cohorts": ("Cohorts", ("cohort:write",)),
    "surveys": ("Surveys", ("survey:write",)),
    "actions": ("Actions", ("action:write",)),
    "annotations": ("Annotations", ("annotation:write",)),
}

REPOSITORY_SCOPE = "github-other-repositories"
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
REPOSITORY_PREFIX = "Use only "
REPOSITORY_SUFFIX = " for code changes."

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
    REPOSITORY_SCOPE,
)
REPLY_ACTION_PATTERN = r"[a-z0-9][a-z0-9_-]{0,69}-reply"
UNSUPPORTED_RULE = "Choose an action that Hogs can enforce."


def enforced_action(kind: object) -> bool:
    return isinstance(kind, str) and (
        kind in ENFORCED_ACTIONS
        or re.fullmatch(REPLY_ACTION_PATTERN, kind) is not None
        or kind.startswith(POSTHOG_ACCESS_PREFIX)
        and kind.removeprefix(POSTHOG_ACCESS_PREFIX) in POSTHOG_WRITE_AREAS
    )


def enforced_rule(rule: dict[str, Any]) -> bool:
    return any(
        enforced_effect(effect, kind) and (kind != REPOSITORY_SCOPE or repository_scope(rule["text"]) is not None)
        for effect, kind in rule["effect"].items()
    )


def enforced_effect(effect: str, kind: str) -> bool:
    if kind == REPOSITORY_SCOPE:
        return effect == "Deny"
    return effect in {"Allow", "Ask", "Deny"} and enforced_action(kind)


def valid_repository(value: str) -> bool:
    return bool(REPOSITORY_NAME.fullmatch(value) and value.split("/")[1] not in {".", ".."})


def repository_scope(text: str) -> str | None:
    if not text.startswith(REPOSITORY_PREFIX) or not text.endswith(REPOSITORY_SUFFIX):
        return None
    name = text.removeprefix(REPOSITORY_PREFIX).removesuffix(REPOSITORY_SUFFIX)
    return name if valid_repository(name) else None
