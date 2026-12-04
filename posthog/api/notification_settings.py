import re
from collections.abc import Mapping
from typing import Any, cast

from django.db.models import F

from rest_framework import serializers
from rest_framework.request import Request

from posthog.models import OrganizationMembership, Team, User
from posthog.models.organization_notification_lock import GovernedSetting, notification_locks_for_users
from posthog.models.user import Notifications
from posthog.permissions import check_team_within_credential_scope

from products.notifications.backend.facade.api import NotificationType

_VALID_NOTIFICATION_TYPE_VALUES: frozenset[str] = frozenset(t.value for t in NotificationType)
MAX_PIPELINE_NOTIFICATIONS = 1000
_PIPELINE_ID_PATTERN = re.compile(r"^(?:hog_function|batch_export|plugin_config):[0-9a-zA-Z-]{1,128}$")


def _reject_locked_notification_settings(user: User, incoming: Notifications, current: Mapping[str, Any]) -> None:
    """Stop a member changing a setting their organization enforces.

    The settings page disables these controls, but the disabling has to be enforced here too, or
    the rule is only a suggestion to anyone using the API directly. Only a changed value is
    refused: the page submits the whole map on every save, so an untouched governed setting has
    to pass through.

    Deliberately not scoped to one organization: a value the member stores is the one every
    organization that has no rule of its own falls back to, so any single rule freezes it.
    """
    locks = notification_locks_for_users([user.id]).get(user.id, {})
    if not locks:
        return

    for key, value in incoming.items():
        if isinstance(value, dict):
            stored: dict = current.get(key) or {}
            blocked = [
                scope_id
                for scope_id, scoped_value in value.items()
                if GovernedSetting(setting=key, scope_id=str(scope_id)) in locks
                and stored.get(scope_id) != scoped_value
            ]
            if blocked:
                raise serializers.ValidationError(
                    f"{key} is set by your organization for {', '.join(sorted(blocked))} and cannot be changed here",
                    code="permission_denied",
                )
        elif GovernedSetting(setting=key, scope_id="") in locks and current.get(key) != value:
            raise serializers.ValidationError(
                f"{key} is set by your organization and cannot be changed here",
                code="permission_denied",
            )


def _validate_pipeline_notifications(incoming: dict, merged: dict) -> None:
    for pipeline_id in incoming:
        if not isinstance(pipeline_id, str) or not _PIPELINE_ID_PATTERN.match(pipeline_id):
            raise serializers.ValidationError(
                f"Invalid pipeline id: {pipeline_id!r}",
                code="invalid_input",
            )
    if len(merged) > MAX_PIPELINE_NOTIFICATIONS:
        raise serializers.ValidationError(
            f"pipeline_notifications_disabled cannot have more than {MAX_PIPELINE_NOTIFICATIONS} entries",
            code="invalid_input",
        )


# ASCII digits only: `str.isdigit` also accepts characters such as "²" that `int` rejects.
_PROJECT_ID_PATTERN = re.compile(r"[1-9][0-9]{0,18}")
MAX_MESSAGING_FAILURE_PROJECTS = 1000
_MAX_BIGINT = 2**63 - 1
_WORKFLOW_FAILING_BELL = NotificationType.MESSAGING_WORKFLOW_FAILING.value


def _validate_team_ids(incoming: dict, merged: dict) -> None:
    for team_id in incoming:
        if not isinstance(team_id, str) or not _PROJECT_ID_PATTERN.fullmatch(team_id):
            raise serializers.ValidationError(
                f"messaging_failures_disabled keys must be project ids, got {team_id!r}", code="invalid_input"
            )
    # An unmuted project is the default, so dropping it frees its slot under the cap.
    for team_id in [team_id for team_id, muted in merged.items() if not muted]:
        del merged[team_id]
    if len(merged) > MAX_MESSAGING_FAILURE_PROJECTS:
        raise serializers.ValidationError(
            f"You can turn off workflow failure emails for at most {MAX_MESSAGING_FAILURE_PROJECTS:,} projects. "
            "Turn off fewer projects, or turn some back on.",
            code="invalid_input",
        )


_DICT_KEY_VALIDATORS = {
    "pipeline_notifications_disabled": _validate_pipeline_notifications,
    "messaging_failures_disabled": _validate_team_ids,
}


def _reject_projects_outside_the_credential(
    request: Request | None, incoming: Notifications, current: Notifications
) -> None:
    # `/api/users/@me/` skips the token's project check, so a token scoped to one project could mute another.
    if request is None:
        return
    stored_bells: dict = (current.get("realtime_notifications_disabled") or {}).get(_WORKFLOW_FAILING_BELL) or {}
    incoming_bells: dict = (incoming.get("realtime_notifications_disabled") or {}).get(_WORKFLOW_FAILING_BELL) or {}
    for stored, changes in (
        (current.get("messaging_failures_disabled") or {}, incoming.get("messaging_failures_disabled") or {}),
        (stored_bells, incoming_bells),
    ):
        for team_id, muted in changes.items():
            if stored.get(team_id) != muted and _PROJECT_ID_PATTERN.fullmatch(str(team_id)):
                check_team_within_credential_scope(request, int(team_id))


def _reject_environment_ids(instance: User, incoming: Notifications) -> None:
    ids = [
        int(team_id)
        for team_id, muted in (incoming.get("messaging_failures_disabled") or {}).items()
        if muted and int(team_id) <= _MAX_BIGINT
    ]
    if not ids:
        return
    # The email mute keys on the project, so an environment's id would store a mute the sender never reads.
    # This runs after the credential check and only over the user's organizations, so it names no team out of reach.
    environment = (
        Team.objects.filter(
            id__in=ids,
            organization_id__in=OrganizationMembership.objects.filter(user=instance).values("organization_id"),
        )
        .exclude(project_id=F("id"))
        .values_list("id", flat=True)
        .first()
    )
    if environment is not None:
        raise serializers.ValidationError(
            f"messaging_failures_disabled keys must be project ids, got environment {environment}",
            code="invalid_input",
        )


def validate_notification_settings(
    instance: User, notification_settings: Notifications, request: Request | None = None
) -> Notifications:
    stored_settings = instance.notification_settings
    current_settings: dict[str, Any] = dict(stored_settings)

    _reject_locked_notification_settings(instance, notification_settings, current_settings)

    dict_notification_keys = (
        "project_weekly_digest_disabled",
        "error_tracking_weekly_digest_project_enabled",
        "web_analytics_weekly_digest_project_enabled",
        "organization_member_join_email_disabled",
        "pipeline_notifications_disabled",
        "messaging_failures_disabled",
    )

    for key, value in notification_settings.items():
        if key not in Notifications.__annotations__:
            raise serializers.ValidationError(
                f"Key {key} is not valid as a key for notification settings",
                code="invalid_input",
            )

        expected_type = Notifications.__annotations__[key]

        if key in dict_notification_keys:
            if not isinstance(value, dict):
                raise serializers.ValidationError(
                    f"{key} must be a dictionary mapping IDs to boolean values",
                    code="invalid_input",
                )
            for _, disabled in value.items():
                if not isinstance(disabled, bool):
                    raise serializers.ValidationError(
                        f"Notification setting values must be boolean, got {type(disabled)} instead",
                        code="invalid_input",
                    )
            merged = {**current_settings.get(key, {}), **value}
            validate_keys = _DICT_KEY_VALIDATORS.get(key)
            if validate_keys:
                validate_keys(value, merged)
            current_settings[key] = merged
        elif key == "realtime_notifications_disabled":
            if not isinstance(value, dict):
                raise serializers.ValidationError(
                    "realtime_notifications_disabled must be a dict",
                    code="invalid_input",
                )
            for type_key, team_map in value.items():
                if type_key not in _VALID_NOTIFICATION_TYPE_VALUES:
                    raise serializers.ValidationError(
                        f"Unknown notification type {type_key}",
                        code="invalid_input",
                    )
                if not isinstance(team_map, dict):
                    raise serializers.ValidationError(
                        f"Per-type value for {type_key} must be a dict of team_id to bool",
                        code="invalid_input",
                    )
                for _team_id, disabled in team_map.items():
                    if not isinstance(disabled, bool):
                        raise serializers.ValidationError(
                            f"Disabled flag for {type_key} must be boolean, got {type(disabled)}",
                            code="invalid_input",
                        )
            existing = current_settings.get("realtime_notifications_disabled", {}) or {}
            realtime_merged: dict[str, dict[str, bool]] = {**existing}
            for type_key, team_map in value.items():
                realtime_merged[type_key] = {**(existing.get(type_key, {}) or {}), **team_map}
            current_settings["realtime_notifications_disabled"] = realtime_merged
        elif key == "data_pipeline_error_threshold":
            if not isinstance(value, (int, float)):
                raise serializers.ValidationError(
                    f"data_pipeline_error_threshold must be a number, got {type(value)} instead",
                    code="invalid_input",
                )
            if value < 0.0 or value > 1.0:
                raise serializers.ValidationError(
                    f"data_pipeline_error_threshold must be between 0.0 and 1.0, got {value}",
                    code="invalid_input",
                )
            current_settings[key] = float(value)
        else:
            # For non-dict settings, validate type directly
            if not isinstance(value, expected_type):
                raise serializers.ValidationError(
                    f"{value} is not a valid type for notification settings, should be {expected_type}",
                    code="invalid_input",
                )
            current_settings[key] = value

    _reject_projects_outside_the_credential(request, notification_settings, stored_settings)
    _reject_environment_ids(instance, notification_settings)

    # Older mobile clients expose one switch for both chat and loop notifications.
    if "mobile_push_tasks_enabled" in notification_settings:
        for feature_key in ("mobile_push_chat_enabled", "mobile_push_loops_enabled"):
            if feature_key not in notification_settings:
                current_settings[feature_key] = notification_settings["mobile_push_tasks_enabled"]

    return cast(Notifications, current_settings)
