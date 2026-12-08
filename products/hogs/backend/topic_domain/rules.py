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


PERMISSION_LABELS = {
    "start-follow-up": "Start follow-up tasks",
    REPOSITORY_SCOPE: "Work in other repositories",
    "user-reply": "Reply in your inbox",
    "topic-reply": "Reply to other Hogs",
    "slack-reply": "Reply in Slack",
    "slack-post-general": "Post in Slack #general",
    "github-reply": "Reply on GitHub",
    "linear-reply": "Reply in Linear",
    "jira-reply": "Reply in Jira",
    "gitlab-reply": "Reply in GitLab",
    "posthog-reply": "Reply in PostHog",
    **{f"{POSTHOG_ACCESS_PREFIX}{area}": label for area, (label, _) in POSTHOG_WRITE_AREAS.items()},
}


def permission_label(key: str) -> str:
    return PERMISSION_LABELS.get(key) or f"Reply in {key.removesuffix('-reply').replace('-', ' ').replace('_', ' ')}"


def permission_overrides(state: dict) -> dict:
    topic = state.get("topic", {})
    if "permissions" in topic:
        return topic["permissions"]
    entries = {}
    for rule in topic.get("rules", []):
        if not enforced_rule(rule):
            continue
        value, key = next(iter(rule["effect"].items()))
        item = {"value": value, "id": rule["id"], "at": rule.get("created_at", topic.get("created_at", ""))}
        if key == REPOSITORY_SCOPE:
            item["detail"] = [repository_scope(rule["text"])]
        entries[key] = item
    for area, at in state.get("posthog_denials", {}).items():
        key = f"{POSTHOG_ACCESS_PREFIX}{area}"
        if key in PERMISSION_LABELS and (key not in entries or at >= entries[key]["at"]):
            entries[key] = {"value": "Deny", "id": None, "at": at}
    return entries


def permission_choice(state: dict, key: str) -> tuple[str, str | None]:
    row = permission_overrides(state).get(key, {})
    return row.get("value", "Allow" if key == REPOSITORY_SCOPE else "Ask"), row.get("id")


def allows_all_posthog_changes(state: dict) -> bool:
    return state.get("topic", {}).get("posthog_changes") == "allow_all"


def effective_permission_value(state: dict, key: str) -> str:
    value, _ = permission_choice(state, key)
    if value != "Deny" and key.startswith(POSTHOG_ACCESS_PREFIX) and allows_all_posthog_changes(state):
        return "Allow"
    return value


def compatible_rules(state: dict) -> list[dict]:
    topic = state.get("topic", {})
    if "permissions" not in topic:
        return topic.get("rules", [])
    result = []
    for key, row in topic["permissions"].items():
        if not enforced_action(key) or row.get("id") is None:
            continue
        text = f"{permission_label(key)}: {row['value']}"
        if key == REPOSITORY_SCOPE and row.get("detail"):
            text = f"{REPOSITORY_PREFIX}{', '.join(row['detail'])}{REPOSITORY_SUFFIX}"
        result.append(
            {
                "id": row["id"],
                "text": text,
                "effect": {row["value"]: key},
                "from_task": None,
                "created_at": row["at"],
            }
        )
    return result
