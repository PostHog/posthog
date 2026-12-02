"""Serializers for the notification destinations of a platform-owned alert.

A kind whose alerts the platform creates natively keeps its destinations as `AlertDestination` rows.
The platform alert API lists, adds and deletes them for every such kind, with the kind's own access rules.
"""

import re
from collections.abc import Collection
from typing import Any, Final, cast
from uuid import UUID

from django.db import models

from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from posthog.integrations import IntegrationManager, IntegrationNotFound
from posthog.models import Team

from products.access_control.backend.facade.api import organization_role_names
from products.alerts_platform.backend.facade.api import redact_destination_data
from products.alerts_platform.backend.facade.contracts import (
    MAX_STORED_INTEGER,
    AlertDestinationData,
    AlertEventKind,
    DestinationType,
    PagerDutyRegion,
    PagerDutySeverity,
    SourceKind,
    StoredAlertDestination,
)
from products.alerts_platform.backend.facade.delivery import eligible_subscriber_user_ids, refused_destination

# Each destination is another message every time the alert fires, so one alert has only a few.
MAX_DESTINATIONS_PER_ALERT: Final = 5
# Stops a malformed request becoming a huge query.
MAX_DESTINATION_IDS_PER_DELETE_REQUEST: Final = 100
MAX_RECIPIENTS_PER_DESTINATION: Final = 20
PLATFORM_DESTINATION_TYPES: Final = (
    DestinationType.SLACK,
    DestinationType.WEBHOOK,
    DestinationType.TEAMS,
    DestinationType.DISCORD,
    DestinationType.PAGERDUTY,
    DestinationType.EMAIL,
    DestinationType.IN_APP,
)
# What a destination hears when the request names no kinds. An incident manager hears the trigger and
# resolve of every firing, which delivery sends it for firing and resolved.
_DEFAULT_EVENT_KINDS: Final[dict[DestinationType, tuple[AlertEventKind, ...]]] = {
    DestinationType.PAGERDUTY: (AlertEventKind.FIRING, AlertEventKind.RESOLVED),
}
_MESSAGE_EVENT_KINDS: Final = (
    AlertEventKind.FIRING,
    AlertEventKind.RESOLVED,
    AlertEventKind.ERRORED,
    AlertEventKind.BROKEN,
)
_WEBHOOK_FIELDS: Final = ("webhook_url",)
_PAGERDUTY_ROUTING_KEY_RE: Final = re.compile(r"[A-Za-z0-9]{32}")
_REQUIRED_FIELDS: Final[dict[DestinationType, tuple[str, ...]]] = {
    DestinationType.SLACK: ("slack_workspace_id", "slack_channel_id"),
    DestinationType.WEBHOOK: _WEBHOOK_FIELDS,
    DestinationType.TEAMS: _WEBHOOK_FIELDS,
    DestinationType.DISCORD: _WEBHOOK_FIELDS,
    DestinationType.PAGERDUTY: ("pagerduty_routing_key",),
    DestinationType.INCIDENT_IO: ("incident_io_alert_source_config_id", "incident_io_secret"),
    DestinationType.EMAIL: (),
    DestinationType.IN_APP: (),
}
# The fields each type stores. Redaction knows only its own type's credential, so a field of another
# type would be stored and then shown in full.
_FIELDS_BY_TYPE: Final[dict[DestinationType, tuple[str, ...]]] = {
    DestinationType.SLACK: ("slack_workspace_id", "slack_channel_id", "slack_channel_name"),
    DestinationType.WEBHOOK: _WEBHOOK_FIELDS,
    DestinationType.TEAMS: _WEBHOOK_FIELDS,
    DestinationType.DISCORD: _WEBHOOK_FIELDS,
    DestinationType.PAGERDUTY: ("pagerduty_routing_key", "pagerduty_severity", "pagerduty_region"),
    DestinationType.INCIDENT_IO: ("incident_io_alert_source_config_id", "incident_io_secret"),
    DestinationType.EMAIL: ("email_user_ids", "email_role_ids"),
    DestinationType.IN_APP: ("in_app_user_ids", "in_app_role_ids"),
}
# Choices classes for the serializers below. TextChoices supports this functional API at runtime, but
# its type stubs only describe member construction. The destination types carry their display labels,
# so the OpenAPI enum is named after this class. The others keep label equal to value, so they share
# the names their ENUM_NAME_OVERRIDES entries give them.
PlatformAlertDestinationType = cast(Any, models.TextChoices)(
    "PlatformAlertDestinationType",
    [(member.name, (member.value, member.label)) for member in PLATFORM_DESTINATION_TYPES],
)
PagerDutySeverityChoices = cast(Any, models.TextChoices)(
    "PagerDutySeverityChoices", [(member.name, (member.value, member.value)) for member in PagerDutySeverity]
)
PagerDutyRegionChoices = cast(Any, models.TextChoices)(
    "PagerDutyRegionChoices", [(member.name, (member.value, member.value)) for member in PagerDutyRegion]
)
PlatformAlertDestinationEventKind = cast(Any, models.TextChoices)(
    "PlatformAlertDestinationEventKind",
    [(member.name, (member.value, member.value)) for member in _MESSAGE_EVENT_KINDS],
)


class PlatformAlertDestinationSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID of the destination. Send it to the delete endpoint to remove it.")
    type = serializers.ChoiceField(
        choices=PlatformAlertDestinationType.choices, help_text="Notification destination type."
    )
    enabled = serializers.BooleanField(help_text="Whether the destination is sent to.")
    event_kinds = serializers.ListField(
        child=serializers.ChoiceField(choices=PlatformAlertDestinationEventKind.choices),
        help_text="The alert transitions the destination hears about. A PagerDuty destination hears the incident "
        "trigger and resolve of every firing.",
    )
    slack_workspace_id = serializers.IntegerField(
        required=False, help_text="Integration ID of the Slack workspace. Set when type=slack."
    )
    slack_channel_id = serializers.CharField(required=False, help_text="Slack channel ID. Set when type=slack.")
    slack_channel_name = serializers.CharField(
        required=False, help_text="Human-readable Slack channel name. Set when type=slack."
    )
    webhook_url = serializers.CharField(
        required=False,
        help_text="Webhook endpoint reduced to scheme and host. The path, query and userinfo carry the secret.",
    )
    pagerduty_routing_key = serializers.CharField(
        required=False, help_text="PagerDuty integration key reduced to its last four characters."
    )
    pagerduty_severity = serializers.ChoiceField(
        choices=PagerDutySeverityChoices.choices,
        required=False,
        help_text="Severity of the PagerDuty incident.",
    )
    pagerduty_region = serializers.ChoiceField(
        choices=PagerDutyRegionChoices.choices,
        required=False,
        help_text="PagerDuty service region the events go to.",
    )
    email_user_ids = serializers.ListField(
        child=serializers.IntegerField(), required=False, help_text="Project member IDs selected for email."
    )
    email_role_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, help_text="Organization role IDs selected for email."
    )
    in_app_user_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        help_text="Project member IDs selected for in-app notifications.",
    )
    in_app_role_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="Organization role IDs selected for in-app notifications.",
    )


class RecipientUserIdField(serializers.IntegerField):
    def to_internal_value(self, data: Any) -> int:
        if type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


class PlatformAlertCreateDestinationSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=PlatformAlertDestinationType.choices, help_text="Notification destination type."
    )
    slack_workspace_id = serializers.IntegerField(
        required=False, help_text="Integration ID for the Slack workspace. Required when type=slack."
    )
    slack_channel_id = serializers.CharField(required=False, help_text="Slack channel ID. Required when type=slack.")
    slack_channel_name = serializers.CharField(
        required=False, allow_blank=True, help_text="Human-readable channel name for display."
    )
    webhook_url = serializers.URLField(
        required=False, help_text="HTTPS endpoint to post to. Required for webhook, teams and discord."
    )
    pagerduty_routing_key = serializers.CharField(
        required=False,
        trim_whitespace=True,
        help_text="Integration key of a PagerDuty Events API v2 integration. Required when type=pagerduty.",
    )
    pagerduty_severity = serializers.ChoiceField(
        choices=PagerDutySeverityChoices.choices,
        required=False,
        default=PagerDutySeverity.CRITICAL.value,
        help_text="Severity PagerDuty records on the incident. Used when type=pagerduty.",
    )
    pagerduty_region = serializers.ChoiceField(
        choices=PagerDutyRegionChoices.choices,
        required=False,
        default=PagerDutyRegion.US.value,
        help_text="PagerDuty service region of the account. Used when type=pagerduty.",
    )
    email_user_ids = serializers.ListField(
        child=RecipientUserIdField(min_value=1, max_value=MAX_STORED_INTEGER),
        required=False,
        max_length=MAX_RECIPIENTS_PER_DESTINATION,
        help_text="Project member IDs with Error tracking access. For email, select at least one member or role.",
    )
    email_role_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=MAX_RECIPIENTS_PER_DESTINATION,
        help_text="Organization role IDs. Email reaches only role members who can view Error tracking in the project.",
    )
    in_app_user_ids = serializers.ListField(
        child=RecipientUserIdField(min_value=1, max_value=MAX_STORED_INTEGER),
        required=False,
        max_length=MAX_RECIPIENTS_PER_DESTINATION,
        help_text="Project member IDs with Error tracking access. For in-app notifications, select at least one member or role.",
    )
    in_app_role_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=MAX_RECIPIENTS_PER_DESTINATION,
        help_text="Organization role IDs. In-app notifications reach only role members who can view Error tracking in the project.",
    )
    event_kinds = serializers.ListField(
        child=serializers.ChoiceField(choices=PlatformAlertDestinationEventKind.choices),
        required=False,
        min_length=1,
        help_text="The alert transitions to send about. Defaults to every kind, or to firing and resolved for "
        "PagerDuty, which then hears each incident's trigger and resolve.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        data = destination_data(attrs)
        check_pagerduty_routing_key(data)
        # The platform's write path checks the rest. Refusing here names the field at fault.
        if refusal := refused_destination(data):
            raise ValidationError({"webhook_url": refusal} if data.get("webhook_url") is not None else refusal)
        kinds = attrs.get("event_kinds") or _DEFAULT_EVENT_KINDS.get(data["type"], _MESSAGE_EVENT_KINDS)
        return {"data": data, "event_kinds": tuple(AlertEventKind(kind) for kind in kinds)}


class PlatformAlertDeleteDestinationSerializer(serializers.Serializer):
    destination_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="IDs of the destinations to delete, as the list endpoint returns them.",
    )


def destination_data(attrs: dict[str, Any]) -> AlertDestinationData:
    """The fields of the chosen type from a validated request. Fields of other types are dropped."""
    destination_type = DestinationType(attrs["type"])
    if destination_type in (DestinationType.EMAIL, DestinationType.IN_APP):
        user_field, role_field = _FIELDS_BY_TYPE[destination_type]
        return _recipient_destination_data(
            destination_type, user_ids=attrs.get(user_field, ()), role_ids=attrs.get(role_field, ())
        )
    # The PagerDuty fields have defaults, so they arrive for every type. Each type keeps only its own.
    data = cast(
        AlertDestinationData,
        {key: attrs[key] for key in _FIELDS_BY_TYPE[destination_type] if key in attrs},
    )
    data["type"] = destination_type
    # Checked before the view reads them, so a missing field answers 400 with its name.
    if missing := [key for key in _REQUIRED_FIELDS[destination_type] if not data.get(key)]:
        raise ValidationError(dict.fromkeys(missing, f"Required for {destination_type.label} destinations."))
    return data


def _recipient_destination_data(
    destination_type: DestinationType, *, user_ids: Collection[int], role_ids: Collection[UUID]
) -> AlertDestinationData:
    users = sorted(set(user_ids))
    roles = sorted({str(role_id) for role_id in role_ids})
    user_field, _ = _FIELDS_BY_TYPE[destination_type]
    if not users and not roles:
        raise ValidationError({user_field: "Choose at least one project member or organization role."})
    if len(users) + len(roles) > MAX_RECIPIENTS_PER_DESTINATION:
        raise ValidationError(
            {user_field: f"Choose at most {MAX_RECIPIENTS_PER_DESTINATION} members and roles in total."}
        )
    data: AlertDestinationData = {"type": destination_type}
    if destination_type == DestinationType.EMAIL:
        if users:
            data["email_user_ids"] = users
        if roles:
            data["email_role_ids"] = roles
    else:
        if users:
            data["in_app_user_ids"] = users
        if roles:
            data["in_app_role_ids"] = roles
    return data


def check_pagerduty_routing_key(data: AlertDestinationData) -> None:
    routing_key = data.get("pagerduty_routing_key")
    if routing_key is not None and not _PAGERDUTY_ROUTING_KEY_RE.fullmatch(routing_key):
        raise ValidationError(
            {
                "pagerduty_routing_key": "Enter the 32-character integration key of a PagerDuty Events API v2 integration."
            }
        )


def check_slack_workspace(team_id: int, data: AlertDestinationData) -> None:
    if data["type"] != DestinationType.SLACK:
        return
    # The accessor native delivery sends through, so a destination it would refuse is never saved.
    try:
        IntegrationManager.slack.oauth.get(team_id, data["slack_workspace_id"])
    except IntegrationNotFound:
        raise ValidationError({"slack_workspace_id": "Choose a Slack workspace connected to this project."})


def check_destination_recipients(
    team: Team, source: SourceKind, configuration_id: UUID, data: AlertDestinationData
) -> None:
    if data["type"] not in (DestinationType.EMAIL, DestinationType.IN_APP):
        return
    if source != SourceKind.ERROR_TRACKING:
        raise ValidationError({"type": "Email and in-app destinations are only available for error tracking alerts."})
    user_field, role_field = _FIELDS_BY_TYPE[data["type"]]
    if data["type"] == DestinationType.IN_APP:
        user_ids, stored_role_ids = data.get("in_app_user_ids", []), data.get("in_app_role_ids", [])
    else:
        user_ids, stored_role_ids = data.get("email_user_ids", []), data.get("email_role_ids", [])
    if (
        user_ids
        and eligible_subscriber_user_ids(source, team=team, configuration_id=configuration_id, user_ids=user_ids)
        != user_ids
    ):
        raise ValidationError({user_field: "Choose project members who can view Error tracking."})
    if role_ids := {UUID(role_id) for role_id in stored_role_ids}:
        if set(organization_role_names(organization_id=team.organization_id, role_ids=role_ids)) != role_ids:
            raise ValidationError({role_field: "Choose roles from this project's organization."})


def serialized_destination(destination: StoredAlertDestination) -> dict[str, Any]:
    target = redact_destination_data(destination.data)
    has_addresses = bool(target.pop("email_addresses", None))
    has_recipient_ids = bool(target.get("email_user_ids") or target.get("email_role_ids"))
    return {
        "id": destination.id,
        "enabled": destination.enabled and not (has_addresses and not has_recipient_ids),
        "event_kinds": [kind.value for kind in destination.event_kinds],
        **target,
    }
