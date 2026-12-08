"""How a data quality alert reads in a platform notification."""

from typing import Final
from uuid import UUID

from posthog.utils import absolute_uri

from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    AnnouncedTransition,
    MessageDetail,
    MessageLink,
    SourceDescription,
)

CHECK_ID_LABEL: Final = "check_id"
CHECK_LABEL: Final = "check"
STATUS_LABEL: Final = "status"
SEVERITY_LABEL: Final = "severity"

FAILED_STATUS: Final = "failed"
ERRORED_STATUS: Final = "errored"
NOT_WATCHED_STATUS: Final = "not_watched"

_FIRING_HEADLINES: Final[dict[str, str]] = {
    FAILED_STATUS: "{check} found failing rows",
    ERRORED_STATUS: "{check} could not run",
}
_RESOLVED_HEADLINE: Final = "{check} passes again"
_NOT_WATCHED_HEADLINE: Final = "{check} is no longer watched by this alert"
_NAMELESS_NOT_WATCHED_HEADLINE: Final = "A check is no longer watched by this alert"
_SEVERITY_WORDS: Final[dict[str, str]] = {"error": "Error", "warn": "Warning"}


def data_quality_url(team_id: int) -> str:
    return absolute_uri(f"/project/{team_id}/data-catalog?tab=data-quality")


def alert_url(team_id: int, _configuration_id: UUID) -> str:
    """Where a data quality alert's messages link. The alert has no page of its own yet."""
    return data_quality_url(team_id)


def describe_transition(*, project_id: int, transition: AnnouncedTransition) -> SourceDescription:
    labels = transition.labels
    severity = labels.get(SEVERITY_LABEL)
    details = (MessageDetail(label="Severity", value=_SEVERITY_WORDS.get(severity, severity)),) if severity else ()
    return SourceDescription(
        details=details,
        data_link=MessageLink(label="View checks", url=data_quality_url(project_id)),
        headline=_headline(transition.kind, labels),
    )


def _headline(kind: AlertEventKind, labels: dict[str, str]) -> str | None:
    check = labels.get(CHECK_LABEL)
    status = labels.get(STATUS_LABEL, "")
    if kind == AlertEventKind.FIRING:
        template = _FIRING_HEADLINES.get(status)
        return template.format(check=check) if template and check else None
    if kind != AlertEventKind.RESOLVED:
        return None
    if status == NOT_WATCHED_STATUS:
        return _NOT_WATCHED_HEADLINE.format(check=check) if check else _NAMELESS_NOT_WATCHED_HEADLINE
    return _RESOLVED_HEADLINE.format(check=check) if check else None
