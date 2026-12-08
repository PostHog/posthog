"""The `source_config` of a data quality alert on the alerts platform, and its native lifecycle."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from django.db.models import Q

import structlog
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from posthog.dataclasses import frozen
from posthog.models import Team, User
from posthog.models.tag import tagify_filter

from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    DestinationType,
    GroupingMode,
    IncidentAction,
    InvalidPlatformAlertEdit,
    NativeAlertLifecycle,
    PlatformAlertConfigurationEdit,
    PlatformAlertReader,
    ReadableConfiguration,
    SourceConfigSpec,
)
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType

from ..facade.enums import CheckSeverity
from ..logic.access import can_access
from ..logic.exceptions import SubjectAccessUnverifiable
from ..logic.permissions import authorized_subject_types, checks_visible_to
from ..models import DataQualityCheck
from .wording import CHECK_ID_LABEL, alert_url

logger = structlog.get_logger(__name__)

DATA_QUALITY_ALERTS_FLAG: Final = "platform-alerts-source-data-quality"
CHECK_INTERVAL_MINUTES: Final = 5
MAX_ALERTS_PER_TEAM: Final = 20
MAX_SCOPED_IDS: Final = 100
MAX_SCOPED_TAGS: Final = 50
MAX_TAG_LENGTH: Final = 255

DATA_QUALITY_ALERT_DESTINATION_TYPES: Final = (
    DestinationType.SLACK,
    DestinationType.WEBHOOK,
    DestinationType.TEAMS,
    DestinationType.DISCORD,
    DestinationType.PAGERDUTY,
)
_EVENT_PREFIX: Final = "data_quality_alert"
EVENT_IDS_BY_KIND: Final[dict[str, str]] = {
    kind.value: f"${_EVENT_PREFIX}_{kind.value}"
    for kind in (AlertEventKind.FIRING, AlertEventKind.RESOLVED, AlertEventKind.ERRORED, AlertEventKind.BROKEN)
}
EVENT_IDS_BY_INCIDENT_ACTION: Final[dict[str, str]] = {
    IncidentAction.TRIGGER.value: f"${_EVENT_PREFIX}_incident_opened",
    IncidentAction.RESOLVE.value: f"${_EVENT_PREFIX}_incident_closed",
}

CHECK_FIELDS: Final = (
    "id",
    "team_id",
    "name",
    "check_type",
    "subject_type",
    "subject_name",
    "column_name",
    "table_id",
    "saved_query_id",
    "metric_id",
    "posthog_table",
    "config",
    "severity",
    "enabled",
    "deleted",
    "subject_status",
    "tags",
    "last_status",
)

Severity = Literal["error", "warn"]
ScopedTag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TAG_LENGTH)]


class DataQualityAlertConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_ids: list[UUID] = Field(
        default_factory=list,
        max_length=MAX_SCOPED_IDS,
        description="Checks the alert watches. With tags, a check matches when it is listed here or carries one "
        "of the tags. Both empty watches every check in the project, including checks added later. "
        "The grouping must be by_result_labels with keys [check_id].",
    )
    tags: list[ScopedTag] = Field(
        default_factory=list,
        max_length=MAX_SCOPED_TAGS,
        description="Watches every check that carries one of these tags. Matching ignores case.",
    )
    min_severity: Severity = Field(
        default=CheckSeverity.ERROR.value,
        description="error alerts only on error-severity checks. warn also alerts on warn-severity checks.",
    )

    @field_validator("tags")
    @classmethod
    def _normalize_tags(cls, tags: list[str]) -> list[str]:
        return tagify_filter(tags)


def watches(source_config: Mapping[str, Any], *, check_id: str, tags: Iterable[object], severity: str) -> bool:
    """Whether an alert with this `source_config` watches a check with this id, tags and severity."""
    if severity == CheckSeverity.WARN and source_config.get("min_severity") != CheckSeverity.WARN:
        return False
    scoped_ids = {str(item) for item in source_config.get("check_ids") or []}
    scoped_tags = set(tagify_filter(source_config.get("tags") or []))
    if not scoped_ids and not scoped_tags:
        return True
    return check_id in scoped_ids or bool(scoped_tags & set(tagify_filter(tags)))


def validate_edit(edit: PlatformAlertConfigurationEdit) -> None:
    if edit.grouping.mode != GroupingMode.BY_RESULT_LABELS or edit.grouping.keys != (CHECK_ID_LABEL,):
        raise InvalidPlatformAlertEdit(
            "grouping", f'Set the grouping mode to by_result_labels with keys ["{CHECK_ID_LABEL}"].'
        )
    for field_name in ("evaluation_periods", "datapoints_to_alarm"):
        if getattr(edit, field_name) != 1:
            raise InvalidPlatformAlertEdit(
                field_name, "Data quality alerts check each check's latest run. Set it to 1."
            )


def check_in_team(*, team_id: int, edit: PlatformAlertConfigurationEdit) -> None:
    _require_ids_found(_scoped_ids(edit), _ids_in_team(team_id, _scoped_ids(edit)))


def check_editor_access(*, team_id: int, user_id: int, edit: PlatformAlertConfigurationEdit) -> None:
    """The creator must see every check the alert watches, as its checks run as them."""
    team = Team.objects.get(id=team_id)
    rows = list(DataQualityCheck.objects.for_team(team_id).filter(deleted=False).only(*CHECK_FIELDS))
    watched = _watched_ids(edit.source_config, rows)
    if not watched <= _visible_ids(team, User.objects.get(id=user_id), rows):
        raise InvalidPlatformAlertEdit(
            "source_config", "This alert watches checks you cannot see. Pick only checks or tags you can see."
        )


def readable_alerts(
    *, team_id: int, reader: PlatformAlertReader, configurations: Sequence[ReadableConfiguration]
) -> list[UUID]:
    """The alerts whose watched checks, and the checks behind their groups, the reader can all see."""
    team = Team.objects.get(id=team_id)
    group_ids = {key for configuration in configurations for key in configuration.grouping_keys if is_uuid(key)}
    rows = list(
        DataQualityCheck.objects.for_team(team_id).filter(Q(deleted=False) | Q(id__in=group_ids)).only(*CHECK_FIELDS)
    )
    live = [row for row in rows if not row.deleted]
    existing = {str(row.id) for row in rows}
    visible = _visible_ids(team, User.objects.get(id=reader.user_id), rows)
    return [
        configuration.id
        for configuration in configurations
        if _watched_ids(configuration.source_config, live) | (set(configuration.grouping_keys) & existing) <= visible
    ]


@frozen
class CreatorAccess:
    """The checks each remaining creator may see, and the creators whose access could not be read now."""

    visible: Mapping[int, frozenset[str]]
    unverifiable: frozenset[int]


def creator_access(
    team: Team, creator_ids: Collection[int | None], rows: Collection[DataQualityCheck]
) -> CreatorAccess:
    creators = User.objects.filter(id__in=[creator for creator in creator_ids if creator is not None], is_active=True)
    visible: dict[int, frozenset[str]] = {}
    unverifiable: set[int] = set()
    for creator in creators:
        if not authorization.check(
            resource=Resource.project(team.pk), action=Action.VIEW, subject=Subject(user_id=creator.id)
        ):
            continue
        try:
            visible[creator.id] = _visible_ids(team, creator, rows)
        except SubjectAccessUnverifiable:
            logger.warning("Could not read a data quality alert creator's access", team_id=team.pk)
            unverifiable.add(creator.id)
    return CreatorAccess(visible=visible, unverifiable=frozenset(unverifiable))


def _watched_ids(source_config: Mapping[str, Any], rows: Iterable[DataQualityCheck]) -> set[str]:
    return {
        str(row.id)
        for row in rows
        if watches(source_config, check_id=str(row.id), tags=row.tags or [], severity=row.severity)
    }


def _visible_ids(team: Team, user: User, rows: Collection[DataQualityCheck]) -> frozenset[str]:
    return frozenset(str(row.id) for row in visible_checks(team, user, rows))


def visible_checks(team: Team, user: User, checks: Collection[DataQualityCheck]) -> list[DataQualityCheck]:
    if not checks:
        return []
    subject = Subject(user_id=user.pk)
    with authorization.authorization_session():
        if not can_access(team, subject, ResourceType.QUERY, Action.VIEW):
            return []
        allowed = authorized_subject_types(team, subject, None)
        return checks_visible_to(team, user, [check for check in checks if check.subject_type in allowed], allowed)


def is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _scoped_ids(edit: PlatformAlertConfigurationEdit) -> set[str]:
    return {str(item) for item in edit.source_config.get("check_ids") or []}


def _ids_in_team(team_id: int, ids: set[str]) -> set[str]:
    if not ids:
        return set()
    found = DataQualityCheck.objects.for_team(team_id).filter(id__in=ids, deleted=False).values_list("id", flat=True)
    return {str(check_id) for check_id in found}


def _require_ids_found(ids: set[str], found: set[str]) -> None:
    if missing := sorted(ids - found):
        raise InvalidPlatformAlertEdit(
            "source_config", f"No check you can see in this project has the ID {', '.join(missing)}."
        )


DATA_QUALITY_ALERT_CONFIG: Final = SourceConfigSpec(
    model=DataQualityAlertConfig,
    validate=validate_edit,
    check_in_team=check_in_team,
    editor_access=check_editor_access,
    reader_access=readable_alerts,
    native=NativeAlertLifecycle(
        check_interval_minutes=CHECK_INTERVAL_MINUTES,
        platform_destinations=True,
        max_per_team=MAX_ALERTS_PER_TEAM,
        edit_takes_ownership=True,
    ),
    incident_event_ids=EVENT_IDS_BY_INCIDENT_ACTION,
    alert_url=alert_url,
    rollout_flag=DATA_QUALITY_ALERTS_FLAG,
    access_flag=DATA_QUALITY_ALERTS_FLAG,
)
