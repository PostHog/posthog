from __future__ import annotations

from typing import Any, cast
from urllib.parse import urlparse

from django.db import models

from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from posthog.exceptions import as_drf_validation_error
from posthog.security.url_validation import is_microsoft_teams_webhook_url

from products.alerts_platform.backend.facade.api import validate_destination_data as validate_platform_destination
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationData,
    AlertDestinationValidationError,
    ControlChangeKind,
    DestinationType,
)
from products.alerts_platform.backend.facade.enums import PlatformAlertState
from products.billing_alerts.backend.facade.contracts import MAX_DESTINATIONS_PER_ALERT, BillingAlert

MAX_DESTINATION_IDS_PER_DELETE_REQUEST = 100

BillingAlertDestinationType = cast(Any, models.TextChoices)(
    "BillingAlertDestinationType",
    [
        (member.name, (member.value, member.label))
        for member in (DestinationType.SLACK, DestinationType.WEBHOOK, DestinationType.TEAMS)
    ],
)
BillingAlertMetric = cast(Any, models.TextChoices)(
    "BillingAlertMetric",
    [("SPEND", ("spend", "Spend")), ("PROJECTED_SPEND", ("projected_spend", "Projected spend"))],
)


class BillingAlertDestinationCreateDataSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=BillingAlertDestinationType.choices, help_text="Destination type.")
    slack_workspace_id = serializers.IntegerField(
        required=False, help_text="Slack integration ID in the alert's home project."
    )
    slack_channel_id = serializers.CharField(required=False, help_text="Slack channel ID for alert delivery.")
    slack_channel_name = serializers.CharField(
        required=False, allow_blank=True, help_text="Optional Slack channel name shown in the UI."
    )
    webhook_url = serializers.URLField(
        required=False, help_text="HTTPS webhook URL for webhook or Microsoft Teams delivery."
    )

    def validate(self, attrs: dict) -> dict:
        # A PATCH validates this nested serializer in partial mode, which skips the required check on `type`.
        if "type" not in attrs:
            raise ValidationError({"type": "This field is required."})
        attrs["type"] = DestinationType(attrs["type"])
        data = cast(AlertDestinationData, attrs)
        webhook_url = attrs.get("webhook_url")
        # Before the platform's own check, so a bad URL is reported on its field.
        if data["type"] in (DestinationType.WEBHOOK, DestinationType.TEAMS) and webhook_url:
            parsed_url = urlparse(webhook_url)
            if parsed_url.scheme != "https" or not parsed_url.netloc:
                raise ValidationError({"webhook_url": "Webhook URLs must be valid HTTPS URLs."})
            if data["type"] == DestinationType.TEAMS and not is_microsoft_teams_webhook_url(webhook_url):
                raise ValidationError({"webhook_url": "Enter a supported Microsoft Teams webhook URL."})
        try:
            validate_platform_destination(data)
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)
        return attrs


class BillingAlertDestinationChangesSerializer(serializers.Serializer):
    delete = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="IDs of destinations to remove. An ID of another alert is ignored.",
    )

    def get_fields(self) -> dict[str, serializers.Field]:
        # Declared here because a class attribute named `create` would shadow `Serializer.create`.
        fields = super().get_fields()
        fields["create"] = serializers.ListSerializer(
            child=BillingAlertDestinationCreateDataSerializer(),
            required=False,
            default=list,
            max_length=MAX_DESTINATIONS_PER_ALERT,
            help_text=f"Destinations to add, at most {MAX_DESTINATIONS_PER_ALERT} per alert.",
        )
        return fields


class BillingAlertDestinationSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID of the destination. Send it in destination_changes.delete to remove it.")
    type = serializers.ChoiceField(choices=BillingAlertDestinationType.choices, help_text="Destination type.")
    slack_channel_name = serializers.CharField(
        allow_null=True, help_text="Slack channel name, when type is slack and a name was saved."
    )
    slack_channel_id = serializers.CharField(allow_null=True, help_text="Slack channel ID, when type is slack.")
    webhook_url = serializers.CharField(
        allow_null=True,
        help_text="Webhook endpoint reduced to scheme and host, when type is webhook or teams. The rest can carry a secret.",
    )


class BillingAlertConfigurationSerializer(serializers.Serializer):
    """A billing alert, read from and written to its platform row."""

    id = serializers.UUIDField(read_only=True, help_text="Unique identifier for this billing alert.")
    home_team_id = serializers.IntegerField(
        read_only=True,
        help_text="Project that runs this alert's checks. Its Slack integrations are the ones a Slack destination can use.",
    )
    name = serializers.CharField(max_length=160, help_text="Display name for this billing alert.")
    enabled = serializers.BooleanField(
        required=False, default=True, help_text="Whether the hourly check evaluates this alert."
    )
    metric = serializers.ChoiceField(
        choices=BillingAlertMetric.choices,
        help_text="Billing-period total to evaluate: spend is the current period's total so far, projected_spend "
        "is the projected period-end total with billing limits applied. Both are after discount.",
    )
    threshold_value = serializers.DecimalField(
        max_digits=20,
        decimal_places=6,
        min_value=0,
        help_text="Amount in USD. The alert fires when the billing-period total reaches it.",
    )
    state = serializers.ChoiceField(
        choices=PlatformAlertState.choices, read_only=True, help_text="Current lifecycle state of this alert."
    )
    snoozed_until = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the mute ends, or null when the alert is not muted. Set it with the mute endpoint.",
    )
    next_check_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the next hourly check is due."
    )
    last_notified_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When a notification was last sent for this alert."
    )
    consecutive_failures = serializers.IntegerField(
        read_only=True, help_text="Number of checks in a row that failed to read billing data."
    )
    destination_types = serializers.ListField(
        child=serializers.ChoiceField(choices=BillingAlertDestinationType.choices),
        read_only=True,
        help_text="Types of this alert's notification destinations. List them in full with the destinations endpoint.",
    )
    destination_changes = BillingAlertDestinationChangesSerializer(
        required=False,
        write_only=True,
        help_text="Destinations to add or remove in the same transaction as this write.",
    )
    created_by_id = serializers.IntegerField(
        read_only=True, allow_null=True, help_text="User ID that created this alert."
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When this alert was created.")
    updated_at = serializers.DateTimeField(read_only=True, help_text="When this alert was last updated.")

    def to_representation(self, instance: BillingAlert) -> dict[str, Any]:
        view = instance.configuration
        return super().to_representation(
            {
                "id": view.id,
                "home_team_id": instance.home_team_id,
                "name": view.name,
                "enabled": view.enabled,
                "metric": instance.metric,
                "threshold_value": instance.threshold_value,
                "state": instance.state,
                "snoozed_until": view.snooze_until,
                "next_check_at": view.next_check_at,
                "last_notified_at": instance.last_notified_at,
                "consecutive_failures": view.consecutive_failures,
                "destination_types": list(instance.destination_types),
                "created_by_id": view.created_by_id,
                "created_at": view.created_at,
                "updated_at": view.updated_at,
            }
        )


class BillingAlertMuteSerializer(serializers.Serializer):
    until = serializers.DateTimeField(
        allow_null=True,
        help_text="When the mute ends: in the future and at most 30 days away. Null clears the mute. The alert "
        "keeps being checked while muted, but sends nothing.",
    )


class BillingAlertEventKind(models.TextChoices):
    CHECK = "check", "Check"
    ENABLE = ControlChangeKind.ENABLE.value, "Enable"
    DISABLE = ControlChangeKind.DISABLE.value, "Disable"
    SNOOZE = ControlChangeKind.SNOOZE.value, "Snooze"
    UNSNOOZE = ControlChangeKind.UNSNOOZE.value, "Unsnooze"
    RESET = ControlChangeKind.RESET.value, "Reset"
    CONFIG_CHANGE = ControlChangeKind.CONFIG_CHANGE.value, "Config change"


class BillingAlertEventSerializer(serializers.Serializer):
    occurred_at = serializers.DateTimeField(help_text="When it happened.")
    kind = serializers.ChoiceField(
        choices=BillingAlertEventKind.choices,
        help_text="check for a check that moved the alert's state or failed, else the change a person made.",
    )
    previous_state = serializers.ChoiceField(
        choices=PlatformAlertState.choices, help_text="The alert's state before it."
    )
    state = serializers.ChoiceField(choices=PlatformAlertState.choices, help_text="The alert's state after it.")
    value = serializers.FloatField(
        allow_null=True,
        help_text="The billing-period total in USD the check read. Null for a change or a failed check.",
    )
    error_message = serializers.CharField(allow_null=True, help_text="Why the check failed. Null when it did not.")


class BillingAlertCheckNowResponseSerializer(serializers.Serializer):
    current_value = serializers.DecimalField(
        max_digits=20,
        decimal_places=6,
        allow_null=True,
        help_text="The billing-period total in USD, or null when billing has no total yet.",
    )
    threshold_breached = serializers.BooleanField(
        help_text="Whether the billing-period total reaches the alert's threshold."
    )
