from products.hogs.backend.source_links import connection_key
from products.hogs.backend.topic_domain.rules import (
    PERMISSION_LABELS,
    POSTHOG_ACCESS_PREFIX,
    REPOSITORY_SCOPE,
    effective_permission_value,
    permission_choice,
    permission_label,
    permission_overrides,
)


def permission_groups(state: dict, connectors: list[dict]) -> list[dict]:
    entries = permission_overrides(state)
    message_labels = {key: PERMISSION_LABELS[key] for key in ("user-reply", "topic-reply")}
    for service in connectors:
        if "chat" not in service["usable_by"]:
            continue
        connection = connection_key(service["name"])
        key = f"{connection}-reply"
        message_labels.setdefault(key, PERMISSION_LABELS.get(key, f"Reply in {service['name']}"))
        if connection == "slack":
            message_labels["slack-post-general"] = PERMISSION_LABELS["slack-post-general"]

    def row(key: str, label: str | None = None) -> dict:
        item = {
            "key": key,
            "label": label or permission_label(key),
            "value": permission_choice(state, key)[0],
            "effective_value": effective_permission_value(state, key),
            "default": "Allow" if key == REPOSITORY_SCOPE else "Ask",
        }
        if key == REPOSITORY_SCOPE and (detail := entries.get(key, {}).get("detail")):
            item["detail"] = detail
        elif key == "start-follow-up" and key not in entries:
            item["note"] = "Follow-ups requested in chat can start immediately."
        return item

    groups = [
        {"key": "hog_work", "label": "Hog work", "rows": [row("start-follow-up"), row(REPOSITORY_SCOPE)]},
        {
            "key": "posthog_changes",
            "label": "PostHog changes",
            "rows": [row(key) for key in PERMISSION_LABELS if key.startswith(POSTHOG_ACCESS_PREFIX)],
        },
        {"key": "messages", "label": "Messages", "rows": [row(key, label) for key, label in message_labels.items()]},
    ]
    for service in connectors:
        if service["state"] != "connected":
            continue
        key = f"connector:{service['id']}"
        usable = service["usable_by"]
        foreground = permission_choice(state, f"{key}:foreground")[0]
        foreground_value = "Allow" if "chat" in usable else "Deny" if foreground == "Deny" else "Ask"
        watches_value = "Allow" if "watches" in usable else "Ask"
        routines_value = "Allow" if "routines" in usable else "Ask"
        groups.append(
            {
                "key": key,
                "label": service["name"],
                "href": service["href"],
                "rows": [
                    {
                        "key": f"{key}:foreground",
                        "label": "Use in chat and tasks",
                        "value": foreground_value,
                        "effective_value": foreground_value,
                        "default": "Ask",
                    },
                    {
                        "key": f"{key}:watches",
                        "label": "Use in watches",
                        "value": watches_value,
                        "effective_value": watches_value,
                        "default": "Ask",
                        "locked": True,
                    },
                    {
                        "key": f"{key}:routines",
                        "label": "Use in routines",
                        "value": routines_value,
                        "effective_value": routines_value,
                        "default": "Ask",
                        "locked": True,
                    },
                ],
            }
        )
    return groups
