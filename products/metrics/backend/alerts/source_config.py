"""The `source_config` of a metrics alert on the alerts platform, and its native lifecycle.

A metrics alert has no row of its own in this product. The platform creates and deletes it, and its
destinations are `AlertDestination` rows that go with it.
"""

from typing import Final, Literal, Self

import structlog
from pydantic import BaseModel, ConfigDict, Field, model_validator

from posthog.models import Team
from posthog.permissions import posthog_feature_flag_enabled

from products.alerts_platform.backend.facade.contracts import (
    InvalidPlatformAlertEdit,
    NativeAlertLifecycle,
    PlatformAlertConfigurationEdit,
    SourceConfigSpec,
    source_condition,
)
from products.alerts_platform.backend.facade.enums import OnMissingData
from products.metrics.backend.alerts.destinations import EVENT_IDS_BY_INCIDENT_ACTION
from products.metrics.backend.alerts.wording import alert_url

# A metrics alert checks the latest value of each series, so by default it runs as often as the platform allows.
CHECK_INTERVAL_MINUTES: Final = 1
# The scheduler floors due times onto a grid that restarts each midnight UTC, so only an interval that
# divides an hour keeps every gap between checks the same length.
CHECK_INTERVALS: Final = (1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60)
MAX_ALERTS_PER_TEAM: Final = 20
RAISED_CAP_FLAG: Final = "platform-alerts-source-metrics-raised-cap"
RAISED_MAX_ALERTS_PER_TEAM: Final = 500
MAX_QUERY_LENGTH: Final = 10_000

# Words rather than symbols, because generated API clients build enum keys from the values.
Operator = Literal["gt", "gte", "lt", "lte", "eq", "ne"]


class MetricsPlatformAlertCondition(BaseModel):
    # A NaN threshold compares false with every value, so a saved alert could never fire.
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    kind: Literal["threshold", "present"] = Field(
        default="threshold",
        description="threshold compares each series' latest value with `threshold`. present fires for every "
        "series the query returns, for a query that already filters to the series in breach.",
    )
    operator: Operator | None = Field(
        default=None, description="How a series' value compares with `threshold`. Required for a threshold."
    )
    threshold: float | None = Field(
        default=None, description="The value a series is compared with. Required for a threshold."
    )

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        if self.kind == "threshold" and (self.operator is None or self.threshold is None):
            raise ValueError("A threshold condition needs an operator and a threshold.")
        if self.kind == "present" and (self.operator is not None or self.threshold is not None):
            raise ValueError("A present condition takes no operator or threshold.")
        return self


class MetricsPlatformAlertConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        min_length=1,
        max_length=MAX_QUERY_LENGTH,
        description="A PromQL expression over this project's metrics. Each series it returns is one group. "
        "For a threshold condition, leave the comparison out of the expression.",
    )
    condition: MetricsPlatformAlertCondition = Field(description="When a series is in breach.")


logger = structlog.get_logger(__name__)


def max_alerts_per_team(team_id: int) -> int:
    try:
        team = Team.objects.only("uuid", "organization_id").get(pk=team_id)
        raised = posthog_feature_flag_enabled(
            RAISED_CAP_FLAG,
            str(team.uuid),
            organization_id=team.organization_id,
            team_id=team.pk,
            # A create holds a transaction open while this runs, so it never waits on the flags API.
            only_evaluate_locally=True,
        )
    except Exception:
        logger.exception("metrics_alert_cap_flag_failed", team_id=team_id)
        return MAX_ALERTS_PER_TEAM
    return RAISED_MAX_ALERTS_PER_TEAM if raised else MAX_ALERTS_PER_TEAM


def _validate_edit(edit: PlatformAlertConfigurationEdit) -> None:
    if (
        edit.on_missing_data == OnMissingData.BREACHING
        and source_condition(edit.source_config).get("kind") == "present"
    ):
        raise InvalidPlatformAlertEdit(
            "on_missing_data",
            "Breaching cannot be used with a present condition, because the alert could never resolve.",
        )


METRICS_ALERT_CONFIG: Final = SourceConfigSpec(
    model=MetricsPlatformAlertConfig,
    validate=_validate_edit,
    native=NativeAlertLifecycle(
        check_interval_minutes=CHECK_INTERVAL_MINUTES,
        platform_destinations=True,
        check_intervals=dict.fromkeys(CHECK_INTERVALS),
        max_per_team=max_alerts_per_team,
    ),
    incident_event_ids=EVENT_IDS_BY_INCIDENT_ACTION,
    alert_url=alert_url,
    rollout_flag="platform-alerts-source-metrics",
    # Prometheus fires at the first evaluation a full `for:` after the first breach, so a `for:` of a day
    # at one-minute checks needs a day of checks plus the one that starts it.
    max_evaluation_periods=1441,
    on_missing_data_options=frozenset(OnMissingData),
)
