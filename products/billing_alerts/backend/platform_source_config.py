"""The `source_config` of a billing alert on the alerts platform, and its native lifecycle.

A billing alert has no row of its own in this product. The platform creates and deletes it, and its
destinations are `AlertDestination` rows that go with it.
"""

from decimal import Decimal
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from products.alerts_platform.backend.facade.contracts import (
    NativeAlertLifecycle,
    PlatformAlertConfigurationEdit,
    SourceConfigSpec,
)

# Billing totals change slowly, so an hourly check catches a crossing soon enough and keeps billing-service calls low.
CHECK_INTERVAL_MINUTES: Final = 60

# Each alert is a check every hour against the billing service, so a project holds only a few.
MAX_ALERTS_PER_TEAM: Final = 20

BillingMetric = Literal["spend", "projected_spend"]


class BillingPlatformAlertCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    threshold_value: Decimal = Field(
        ge=0,
        max_digits=20,
        decimal_places=6,
        allow_inf_nan=False,
        description="Amount in USD. The alert fires when the billing-period total reaches it.",
    )


class BillingPlatformAlertConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: BillingMetric = Field(
        description="spend is the current billing period's total so far, after discount. projected_spend is "
        "the projected period-end total with billing limits applied, after discount."
    )
    condition: BillingPlatformAlertCondition = Field(description="When the alert fires.")


def _validate_edit(edit: PlatformAlertConfigurationEdit) -> None:
    # The model holds every rule, and the organization facade fixes the platform settings.
    return None


BILLING_ALERT_CONFIG: Final = SourceConfigSpec(
    model=BillingPlatformAlertConfig,
    validate=_validate_edit,
    native=NativeAlertLifecycle(
        check_interval_minutes=CHECK_INTERVAL_MINUTES,
        platform_destinations=True,
        max_per_team=MAX_ALERTS_PER_TEAM,
    ),
)
