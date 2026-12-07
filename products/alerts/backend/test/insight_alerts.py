from datetime import datetime
from typing import Any

from django.db import transaction
from django.utils import timezone

from rest_framework import status
from rest_framework.test import APIClient

from posthog.schema import ChartDisplayType, EventsNode, IntervalType, TrendsFilter, TrendsQuery

from posthog.models.team import Team
from posthog.models.user import User
from posthog.schema_enums import AlertCalculationInterval

from products.alerts.backend.models.alert import AlertConfiguration, AlertSubscription, Threshold
from products.alerts.backend.presentation.views.alert import _validate_detector_config
from products.product_analytics.backend.facade.models import Insight


def create_insight_alert(team: Team, **overrides: Any) -> AlertConfiguration:
    insight = Insight.objects.create(
        team=team,
        name="insight",
        query=TrendsQuery(
            series=[EventsNode(event="$pageview")],
            interval=IntervalType.DAY,
            trendsFilter=TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
        ).model_dump(),
    )
    threshold = Threshold.objects.create(
        team=team, insight=insight, configuration={"type": "absolute", "bounds": {"upper": 100.0}}
    )
    fields: dict[str, Any] = {
        "team": team,
        "insight": insight,
        "name": "alert",
        "calculation_interval": AlertCalculationInterval.DAILY.value,
        "config": {"type": "TrendsAlertConfig", "series_index": 0},
        "condition": {"type": "absolute_value"},
        "threshold": threshold,
    }
    fields.update(overrides)
    return AlertConfiguration.objects.create(**fields)


_ROW_FIELDS = (
    "name",
    "condition",
    "config",
    "calculation_interval",
    "detector_config",
    "evaluation_delay_intervals",
    "enabled",
    "skip_weekend",
    "investigation_agent_enabled",
)


def create_insight_owned_alert(client: APIClient, *, team: Team, user: User, request: dict[str, Any]) -> dict[str, Any]:
    """Builds the insight row an alert API create body describes, and returns the API's read of it.

    The API creates every alert on the platform, so tests of the insight-owned paths build the row here.
    """
    insight = Insight.objects.get(team=team, id=request["insight"])
    threshold_data = request.get("threshold")
    threshold = (
        Threshold.objects.create(
            team=team,
            insight=insight,
            created_by=user,
            name=threshold_data.get("name", ""),
            configuration=threshold_data["configuration"],
        )
        if threshold_data
        else None
    )
    if request.get("detector_config") is not None:
        request = {**request, "detector_config": _validate_detector_config(request["detector_config"])}
    alert = AlertConfiguration.objects.create(
        team=team,
        insight=insight,
        created_by=user,
        threshold=threshold,
        **{field: request[field] for field in _ROW_FIELDS if field in request},
    )
    for user_id in request.get("subscribed_users", []):
        AlertSubscription.objects.create(user_id=user_id, alert_configuration=alert, created_by=user)
    response = client.get(f"/api/projects/{team.id}/alerts/{alert.id}")
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def move_to_platform(alert: AlertConfiguration, *, at: datetime | None = None) -> None:
    """Hands an insight alert to the platform, as a create does for a new one."""
    from products.alerts.backend.platform_cutover import hand_over  # noqa: PLC0415

    with transaction.atomic():
        locked = (
            AlertConfiguration.objects.select_for_update(of=("self",))
            .select_related("team", "threshold")
            .get(id=alert.id)
        )
        assert hand_over(locked, at or timezone.now())
    alert.refresh_from_db()
