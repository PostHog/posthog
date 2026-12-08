"""Data and error types of billing alerts, as the rest of the product and its API see them."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from posthog.dataclasses import frozen

from products.alerts_platform.backend.facade.contracts import DestinationType, PlatformAlertConfigurationView
from products.alerts_platform.backend.facade.enums import PlatformAlertCheckStatus, PlatformAlertState

# Each destination is another message every time the alert fires, so one alert has only a few.
MAX_DESTINATIONS_PER_ALERT: Final = 5


def threshold_of(source_config: dict[str, Any]) -> Decimal:
    """The USD threshold a billing alert's `source_config` stores as a decimal string."""
    return Decimal(str(source_config["condition"]["threshold_value"]))


class BillingAlertHomeTeamUnavailable(Exception):
    """The organization has no project to run the alert's checks."""


class BillingAlertNotFound(Exception):
    """The organization has no such billing alert."""


class BillingAlertDestinationRefused(Exception):
    """A destination the alert cannot have, such as one over the limit or a Slack workspace of another project."""


class BillingAlertCheckFailed(Exception):
    """A check-now that could not read a usable total, with a message the caller can show."""


@frozen
class BillingAlertWrite:
    """The fields of a partial update. None leaves a field as it is."""

    name: str | None = None
    enabled: bool | None = None
    metric: str | None = None
    threshold_value: Decimal | None = None


@frozen
class BillingAlertNewDestination:
    """A Slack, Microsoft Teams or webhook destination to add to a billing alert."""

    type: DestinationType
    slack_workspace_id: int | None = None
    slack_channel_id: str | None = None
    slack_channel_name: str | None = None
    webhook_url: str | None = None


@frozen
class BillingAlertDestination:
    """One destination of a billing alert, with its credentials left out."""

    id: UUID
    type: DestinationType
    slack_channel_id: str | None = None
    slack_channel_name: str | None = None
    # Scheme and host only: the rest of a webhook URL can carry a secret.
    webhook_url: str | None = None


@frozen
class BillingAlertDestinationChanges:
    create: tuple[BillingAlertNewDestination, ...] = ()
    delete: tuple[UUID, ...] = ()


@frozen
class BillingAlert:
    """One billing alert with what its page shows."""

    configuration: PlatformAlertConfigurationView
    home_team_id: int
    destination_types: tuple[str, ...]

    @property
    def metric(self) -> str:
        return self.configuration.source_config["metric"]

    @property
    def threshold_value(self) -> Decimal:
        return threshold_of(self.configuration.source_config)

    @property
    def state(self) -> str:
        view = self.configuration
        if view.snooze_until is not None and view.snooze_until > datetime.now(UTC):
            return PlatformAlertState.SNOOZED.value
        if view.check_status != PlatformAlertCheckStatus.OK.value:
            return view.check_status
        # A billing alert does not group, so it has at most one instance.
        return view.alerts[0].state if view.alerts else PlatformAlertState.NOT_FIRING.value

    @property
    def last_notified_at(self) -> datetime | None:
        return self.configuration.alerts[0].last_notified_at if self.configuration.alerts else None


@frozen
class BillingAlertPage:
    alerts: tuple[BillingAlert, ...]
    total: int


@frozen
class BillingAlertCheck:
    """What a check would decide now, without recording it."""

    current_value: Decimal | None
    threshold_breached: bool
