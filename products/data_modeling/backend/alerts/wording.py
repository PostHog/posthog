"""How a materialization failure alert reads in a platform notification.

A describer runs on the send path and does no I/O, so everything a message names travels in the
group's labels: the view's id, its name and why it fails.

Imported from `ready()`, so it stays light: no models, no query layer.
"""

from enum import StrEnum
from typing import Final
from uuid import UUID

from posthog.utils import absolute_uri

from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    AnnouncedTransition,
    MessageLink,
    SourceDescription,
)

SAVED_QUERY_ID_LABEL: Final = "saved_query_id"
VIEW_LABEL: Final = "view"
REASON_LABEL: Final = "reason"


class FailureReason(StrEnum):
    SUSPENDED = "suspended"
    QUALITY_BLOCKED = "quality_blocked"
    FAILED = "failed"
    NO_LONGER_WATCHED = "no_longer_watched"


_FIRING_HEADLINES: Final[dict[str, str]] = {
    FailureReason.FAILED: "{view} failed to materialize",
    FailureReason.SUSPENDED: "{view} stopped materializing after 5 failures in a row. Resume it in PostHog.",
    FailureReason.QUALITY_BLOCKED: "{view} was not published: data quality checks failed",
}
_RECOVERED_HEADLINE: Final = "{view} materialized again"
_NO_LONGER_WATCHED_HEADLINE: Final = "{view} is no longer watched by this alert"
_NAMELESS_NO_LONGER_WATCHED_HEADLINE: Final = "A view is no longer watched by this alert"


def models_url(team_id: int) -> str:
    return absolute_uri(f"/project/{team_id}/models")


def view_url(team_id: int, saved_query_id: str) -> str:
    return absolute_uri(f"/project/{team_id}/models/{saved_query_id}/materialization?lookup=saved_query")


def alert_url(team_id: int, _configuration_id: UUID) -> str:
    """Where a materialization alert's messages link. The alert has no page of its own yet."""
    return models_url(team_id)


def describe_transition(*, project_id: int, transition: AnnouncedTransition) -> SourceDescription:
    labels = transition.labels
    saved_query_id = labels.get(SAVED_QUERY_ID_LABEL) or transition.grouping_key
    link = (
        MessageLink(label="View materialization", url=view_url(project_id, saved_query_id))
        if saved_query_id
        else MessageLink(label="View models", url=models_url(project_id))
    )
    return SourceDescription(headline=_headline(transition), data_link=link)


def _headline(transition: AnnouncedTransition) -> str | None:
    view = transition.labels.get(VIEW_LABEL)
    reason = transition.labels.get(REASON_LABEL)
    if reason == FailureReason.NO_LONGER_WATCHED:
        return _NO_LONGER_WATCHED_HEADLINE.format(view=view) if view else _NAMELESS_NO_LONGER_WATCHED_HEADLINE
    if not view:
        return None
    if transition.kind == AlertEventKind.RESOLVED:
        return _RECOVERED_HEADLINE.format(view=view)
    template = _FIRING_HEADLINES.get(reason or FailureReason.FAILED)
    return template.format(view=view) if template else None
