"""The insight hooks the alerts platform calls, registered from `ready()`.

Each hook imports its implementation on its first call. The implementations reach the alert task
helpers, and `ready()` runs in every process, so a module-level import would put them on every
process's startup path.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from uuid import UUID

    from pydantic import JsonValue

    from products.alerts.backend.models.alert import AlertConfiguration
    from products.alerts_platform.backend.facade.contracts import (
        AlertDeliveryRequest,
        AnnouncedTransition,
        EvaluationAnnouncement,
        LegacyEventEmission,
        MessageImage,
        MessageLink,
        PlatformAlertReader,
        SlackMessageContent,
    )


def emit_insight_legacy_events(
    *, request: AlertDeliveryRequest, announcement: EvaluationAnnouncement, emissions: Sequence[LegacyEventEmission]
) -> None:
    from products.alerts.backend import (
        platform_alert_legacy_events,  # noqa: PLC0415 - keeps the alert task helpers off the startup path
    )

    platform_alert_legacy_events.emit_insight_legacy_events(
        request=request, announcement=announcement, emissions=emissions
    )


def insight_chart_image(*, team_id: int, transition: AnnouncedTransition) -> MessageImage | None:
    from products.alerts.backend import (
        platform_alert_legacy_events,  # noqa: PLC0415 - keeps the alert task helpers off the startup path
    )

    return platform_alert_legacy_events.insight_chart_image(team_id=team_id, transition=transition)


def render_insight_slack_message(
    *,
    team_id: int,
    transition: AnnouncedTransition,
    alert_name: str,
    alert_url: str,
    project: MessageLink | None,
    image: MessageImage | None,
) -> SlackMessageContent | None:
    from products.alerts.backend import platform_alert_slack  # noqa: PLC0415 - keeps alert models off the startup path

    return platform_alert_slack.render_insight_slack_message(
        team_id=team_id, transition=transition, alert_name=alert_name, alert_url=alert_url, project=project, image=image
    )


def insight_alert_creator(*, team_id: int, alert_id: UUID) -> int | None:
    from products.alerts.backend.models.alert import (
        AlertConfiguration,  # noqa: PLC0415 - keeps alert models off the startup path
    )
    from products.alerts.backend.platform_insight_alert import (  # noqa: PLC0415
        moved_alert_settings,
        rowless_insight_alert_view,
    )
    from products.alerts_platform.backend.facade.enums import PlatformAlertOwner  # noqa: PLC0415

    row = AlertConfiguration.objects.filter(team_id=team_id, id=alert_id).values("created_by_id", "owner").first()
    if row is not None and row["owner"] != PlatformAlertOwner.PLATFORM:
        return row["created_by_id"]
    if row is not None:
        # A moved alert's creator lives on its copy, which an ownership transfer writes.
        settings = moved_alert_settings(team_id=team_id, alert_ids=[alert_id]).get(alert_id)
        return settings.created_by_id if settings is not None else row["created_by_id"]
    rowless = rowless_insight_alert_view(team_id, alert_id)
    return rowless.created_by_id if rowless is not None else None


def insight_alert_viewer(*, team_id: int, alert_id: UUID, user_id: int) -> bool:
    from posthog.models import User  # noqa: PLC0415 - keeps models off the startup path

    from products.alerts.backend.logic.alert_email import can_view_insight  # noqa: PLC0415

    alert = _insight_alert(team_id, alert_id)
    user = User.objects.filter(id=user_id).first() if alert is not None else None
    return alert is not None and user is not None and can_view_insight(user, alert)


def insight_alert_destination_edit_refusal(
    *, team_id: int, alert_ids: Collection[str], user_id: int, key_scopes: Collection[str] | None
) -> str | None:
    """Why an edit to these insight alerts' destinations through the generic hog functions API must be
    refused, or None. It applies the insight alert API's gates: viewer access to the alert's insight, and
    a metrics scope for a token when the insight is a metrics one, because delivery sends its results."""
    from uuid import UUID  # noqa: PLC0415

    from posthog.models import User  # noqa: PLC0415
    from posthog.schema_enums import NodeKind  # noqa: PLC0415

    from products.alerts.backend.logic.alert_email import can_view_insight  # noqa: PLC0415

    user = User.objects.filter(id=user_id).first()
    for alert_id in alert_ids:
        try:
            alert = _insight_alert(team_id, UUID(alert_id))
        except ValueError:
            continue
        if alert is None:
            continue
        if user is None or not can_view_insight(user, alert):
            return "Editing this alert destination requires viewer access to the alert's insight."
        if alert.insight.alertable_query_kind == NodeKind.METRICS_QUERY and key_scopes_lack_metrics(key_scopes):
            return "Editing this alert destination requires the 'metrics:read' scope, because its insight is a metrics one."
    return None


def stock_insight_alert_destination_advice(
    *,
    team_id: int,
    template_id: str | None,
    inputs: dict[str, JsonValue],
    filters: dict[str, JsonValue],
    masking: dict[str, JsonValue] | None,
    mappings: list[JsonValue] | None,
) -> str | None:
    """A pointer to the alert API when a generic-API create is a stock insight alert destination, or None."""
    from products.alerts.backend.logic import hog_function_create_advice  # noqa: PLC0415

    return hog_function_create_advice.stock_insight_alert_destination_advice(
        team_id=team_id, template_id=template_id, inputs=inputs, filters=filters, masking=masking, mappings=mappings
    )


def viewable_alert_insights(
    *, team_id: int, object_ids: Collection[int | str], reader: PlatformAlertReader
) -> Collection[int | str]:
    """The insights of `object_ids` whose alerts the reader may read through the platform API. It
    applies the insight alert API's read gates: viewer access to the insight, and a metrics scope for
    a token when the insight is a metrics one."""
    from django.db.models import Q

    from posthog.schema_enums import NodeKind

    from products.authorization.backend.facade.contracts import Resource, Subject
    from products.authorization.backend.facade.enums import ResourceType
    from products.authorization.backend.presentation.querysets import filter_queryset
    from products.product_analytics.backend.facade.models import Insight

    insights = filter_queryset(
        Insight.objects.filter(team_id=team_id, id__in=list(object_ids)),
        resource=Resource(type=ResourceType.INSIGHT, project_id=team_id),
        subject=Subject(user_id=reader.user_id),
    )
    if key_scopes_lack_metrics(reader.key_scopes):
        # Filter, then exclude by id, because NOT over a JSON path also drops rows that lack the key.
        insights = insights.exclude(
            id__in=insights.filter(
                Q(query__kind=NodeKind.METRICS_QUERY) | Q(query__source__kind=NodeKind.METRICS_QUERY)
            ).values("id")
        )
    return set(insights.values_list("id", flat=True))


def key_scopes_lack_metrics(key_scopes: Collection[str] | None) -> bool:
    """Whether an API key's scopes leave out both metrics scopes. None means session auth, which
    insight viewer access gates instead."""
    if key_scopes is None or "*" in key_scopes:
        return False
    return not any(scope in key_scopes for scope in ("metrics:read", "metrics:write"))


def _insight_alert(team_id: int, alert_id: UUID) -> AlertConfiguration | None:
    """The insight alert under `alert_id`, from its insight row or, with none, from the platform."""
    from products.alerts.backend.models.alert import AlertConfiguration  # noqa: PLC0415
    from products.alerts.backend.platform_insight_alert import rowless_insight_alert_view  # noqa: PLC0415

    alert = AlertConfiguration.objects.filter(team_id=team_id, id=alert_id).select_related("team", "insight").first()
    if alert is None and (rowless := rowless_insight_alert_view(team_id, alert_id)) is not None:
        alert = AlertConfiguration.from_platform_view(rowless, team_id=team_id)
    return alert


def subscribers_with_insight_access(*, team_id: int, configuration_id: UUID, user_ids: Collection[int]) -> list[int]:
    from products.alerts.backend import (
        platform_insight_alert,  # noqa: PLC0415 - keeps the alert task helpers off the startup path
    )

    return platform_insight_alert.subscribers_with_insight_access(
        team_id=team_id, configuration_id=configuration_id, user_ids=user_ids
    )
