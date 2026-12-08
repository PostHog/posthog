"""The `source_config` of a data quality alert on the alerts platform, and its native lifecycle."""

from collections.abc import Collection, Iterable, Mapping
from typing import Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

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
    SourceConfigSpec,
)
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Subject
from products.authorization.backend.facade.enums import Action, ResourceType

from ..facade.enums import CheckSeverity
from ..logic.access import can_access
from ..logic.permissions import authorized_subject_types, checks_visible_to
from ..models import DataQualityCheck
from .wording import CHECK_ID_LABEL, alert_url

DATA_QUALITY_ALERTS_FLAG: Final = "platform-alerts-source-data-quality"
CHECK_INTERVAL_MINUTES: Final = 5
MAX_ALERTS_PER_TEAM: Final = 20
MAX_SCOPED_IDS: Final = 100
MAX_SCOPED_TAGS: Final = 50

DATA_QUALITY_ALERT_DESTINATION_TYPES: Final = (
    DestinationType.SLACK,
    DestinationType.WEBHOOK,
    DestinationType.TEAMS,
    DestinationType.DISCORD,
    DestinationType.PAGERDUTY,
)
_EVENT_PREFIX: Final = "data_quality_alert"
EVENT_IDS_BY_KIND: Final[dict[str, str]] = {
    kind.value: f"${_EVENT_PREFIX}_{kind.value}" for kind in (AlertEventKind.FIRING, AlertEventKind.RESOLVED)
}
EVENT_IDS_BY_INCIDENT_ACTION: Final[dict[str, str]] = {
    IncidentAction.TRIGGER.value: f"${_EVENT_PREFIX}_incident_opened",
    IncidentAction.RESOLVE.value: f"${_EVENT_PREFIX}_incident_closed",
}

Severity = Literal["error", "warn"]


class DataQualityAlertConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_ids: list[UUID] = Field(
        default_factory=list,
        max_length=MAX_SCOPED_IDS,
        description="Checks the alert watches. With tags, a check matches when it is listed here or carries one "
        "of the tags. Both empty watches every check in the project, including checks added later. "
        "The grouping must be by_result_labels with keys [check_id].",
    )
    tags: list[str] = Field(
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
    """The person saving the alert must be able to see every check it names, as its checks run as them."""
    ids = _scoped_ids(edit)
    if not ids:
        return
    team = Team.objects.get(id=team_id)
    user = User.objects.get(id=user_id)
    checks = list(DataQualityCheck.objects.for_team(team_id).filter(id__in=ids, deleted=False))
    _require_ids_found(ids, {str(check.id) for check in visible_checks_for_creator(team, user, checks)})


def visible_checks_for_creator(team: Team, user: User, checks: Collection[DataQualityCheck]) -> list[DataQualityCheck]:
    subject = Subject(user_id=user.pk)
    with authorization.authorization_session():
        if not can_access(team, subject, ResourceType.QUERY, Action.VIEW):
            return []
        allowed = authorized_subject_types(team, subject, None)
        return checks_visible_to(team, user, [check for check in checks if check.subject_type in allowed], allowed)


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
    native=NativeAlertLifecycle(
        check_interval_minutes=CHECK_INTERVAL_MINUTES,
        platform_destinations=True,
        max_per_team=MAX_ALERTS_PER_TEAM,
        edit_takes_ownership=True,
    ),
    incident_event_ids=EVENT_IDS_BY_INCIDENT_ACTION,
    alert_url=alert_url,
    rollout_flag=DATA_QUALITY_ALERTS_FLAG,
)
