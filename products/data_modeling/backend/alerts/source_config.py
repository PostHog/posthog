"""The `source_config` of a materialization failure alert on the alerts platform, and its native lifecycle.

The alert has no row of its own in this product. The platform creates and deletes it, and keeps its
destinations as `AlertDestination` rows that go with it.
"""

from collections.abc import Collection
from typing import Any, Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from posthog.models.tag import tagify

from products.alerts_platform.backend.facade.contracts import (
    Grouping,
    GroupingMode,
    InvalidPlatformAlertEdit,
    NativeAlertLifecycle,
    PlatformAlertConfigurationEdit,
    SourceConfigSpec,
)
from products.data_modeling.backend.alerts.access import SAVED_QUERY_IDS_KEY, readable_alerts
from products.data_modeling.backend.alerts.destinations import DATA_MODELING_ALERTS_FLAG, EVENT_IDS_BY_INCIDENT_ACTION
from products.data_modeling.backend.alerts.wording import SAVED_QUERY_ID_LABEL, alert_url
from products.data_modeling.backend.models import DataWarehouseSavedQuery

# A materialization runs at most every few minutes, so a few minutes of delay costs nothing a user notices.
CHECK_INTERVAL_MINUTES: Final = 5
MAX_ALERTS_PER_TEAM: Final = 20
MAX_SCOPED_ITEMS: Final = 100
# One outage upstream can fail every view at once. Past this many threads the platform posts one overflow notice.
MAX_FAILING_VIEWS_PER_ALERT: Final = 25
DEFAULT_GROUPING: Final = Grouping(
    mode=GroupingMode.BY_RESULT_LABELS, keys=(SAVED_QUERY_ID_LABEL,), max_instances=MAX_FAILING_VIEWS_PER_ALERT
)

TAGS_KEY: Final = "tags"


class DataModelingAlertConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    saved_query_ids: list[UUID] = Field(
        default_factory=list,
        max_length=MAX_SCOPED_ITEMS,
        description="Views the alert watches. With no views and no tags, the alert watches every materialized view "
        "in the project, including views added later.",
    )
    tags: list[str] = Field(
        default_factory=list,
        max_length=MAX_SCOPED_ITEMS,
        description="The alert also watches every view with any of these tags. Case is ignored.",
    )


def matches_scope(source_config: dict[str, Any], saved_query_id: str, tags: Collection[str]) -> bool:
    """Whether an alert with this `source_config` watches a view with this id and these tags."""
    scoped_ids = {str(item) for item in source_config.get(SAVED_QUERY_IDS_KEY) or []}
    scoped_tags = {tagify(tag) for tag in source_config.get(TAGS_KEY) or []}
    if not scoped_ids and not scoped_tags:
        return True
    return saved_query_id in scoped_ids or not scoped_tags.isdisjoint(tagify(tag) for tag in tags)


def validate_edit(edit: PlatformAlertConfigurationEdit) -> None:
    if edit.grouping.mode != GroupingMode.BY_RESULT_LABELS or edit.grouping.keys != (SAVED_QUERY_ID_LABEL,):
        raise InvalidPlatformAlertEdit(
            "grouping", f'Set the grouping mode to by_result_labels with keys ["{SAVED_QUERY_ID_LABEL}"].'
        )
    if edit.grouping.max_instances > MAX_FAILING_VIEWS_PER_ALERT:
        raise InvalidPlatformAlertEdit(
            "grouping", f"Set the grouping's max_instances to {MAX_FAILING_VIEWS_PER_ALERT} or fewer."
        )
    for field_name in ("evaluation_periods", "datapoints_to_alarm"):
        if getattr(edit, field_name) != 1:
            raise InvalidPlatformAlertEdit(
                field_name, "Materialization alerts check the latest materialization. Set it to 1."
            )


def check_in_team(*, team_id: int, edit: PlatformAlertConfigurationEdit) -> None:
    """The edit's views must be this project's own. Validation cannot check this, because it has no team."""
    ids = {str(item) for item in edit.source_config.get(SAVED_QUERY_IDS_KEY) or []}
    found = {
        str(saved_query_id)
        for saved_query_id in DataWarehouseSavedQuery.objects.filter(team_id=team_id, id__in=ids)
        .exclude(deleted=True)
        .values_list("id", flat=True)
    }
    if missing := sorted(ids - found):
        raise InvalidPlatformAlertEdit(
            SAVED_QUERY_IDS_KEY, f"No view in this project has the ID {', '.join(missing)}. Remove it from the list."
        )


DATA_MODELING_ALERT_CONFIG: Final = SourceConfigSpec(
    model=DataModelingAlertConfig,
    validate=validate_edit,
    check_in_team=check_in_team,
    native=NativeAlertLifecycle(
        check_interval_minutes=CHECK_INTERVAL_MINUTES,
        platform_destinations=True,
        max_per_team=MAX_ALERTS_PER_TEAM,
        edit_takes_ownership=True,
    ),
    incident_event_ids=EVENT_IDS_BY_INCIDENT_ACTION,
    alert_url=alert_url,
    rollout_flag=DATA_MODELING_ALERTS_FLAG,
    access_flag=DATA_MODELING_ALERTS_FLAG,
    readable_alerts=readable_alerts,
    default_grouping=DEFAULT_GROUPING,
)
