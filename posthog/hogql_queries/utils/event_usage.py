from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Optional

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.workload import Workload
from posthog.event_usage import AnalyticsProps, EventSource
from posthog.exceptions_capture import capture_exception
from posthog.kafka_client.routing import get_producer
from posthog.kafka_client.topics import KAFKA_APP_METRICS2
from posthog.models.event.util import format_clickhouse_timestamp
from posthog.utils import cast_timestamp_or_now, relative_date_parse

if TYPE_CHECKING:
    from posthog.models.team import Team

EVENT_USAGE_APP_SOURCE = "event_usage"
PROPERTY_USAGE_APP_SOURCE = "property_usage"

# Turns property extraction and logging on the query path on and off per team, so it can roll out
# gradually and be switched off without a deploy. Event usage logging does not depend on it.
PROPERTY_USAGE_TRACKING_FLAG = "property-usage-tracking"

# A single query can reference very many events or properties (wide HogQL selects, long `event IN (...)`
# lists). Cap what one execution logs so a pathological query can't flood app_metrics2.
MAX_EVENTS_LOGGED_PER_QUERY = 50
MAX_PROPERTIES_LOGGED_PER_QUERY = 50

# Queries tagged with these scenes come from an event or property definition page and describe that
# definition. Logging them would count each page view as usage of the definition the page shows.
# The values match the frontend `Scene` enum in frontend/src/scenes/sceneTypes.ts, which pins them.
USAGE_UNTRACKED_SCENES = frozenset({"EventDefinition", "PropertyDefinition"})


_USAGE_SOURCES = frozenset(str(source) for source in EventSource)


def resolve_usage_source(analytics_props: Optional[AnalyticsProps], tagged_source: object) -> str:
    """Where a query run came from, as the `metric_kind` of its usage rows.

    The caller's analytics properties name the surface when the runner got them, such as an alert or a
    subscription. Otherwise the request tag does. The result is one of the `EventSource` values, or an empty
    string when neither names one: `metric_kind` is a low-cardinality column, so a free-form tag must not reach it.
    """
    source = analytics_props.get("source") if analytics_props else tagged_source
    return str(source) if isinstance(source, str) and source in _USAGE_SOURCES else ""


def event_usage_instance_id(event_name: str) -> str:
    """The app_metrics2 identity of one event definition. Rows keep it forever, so the shape must not change."""
    return f"event:{event_name}"


def property_usage_instance_id(property_type: str, property_name: str, group_type_index: int | None = None) -> str:
    """The app_metrics2 identity of one property definition. Rows keep it forever, so the shape must not change.

    Group properties carry their group type index, because each group type has its own definitions and the same
    name can exist on several of them. The index segment is an integer and the type is a fixed word, so no two
    definitions map to the same id.
    """
    if property_type == "group":
        if not isinstance(group_type_index, int) or isinstance(group_type_index, bool):
            raise ValueError("Group properties need a group type index")
        return f"property:group:{group_type_index}:{property_name}"
    return f"property:{property_type}:{property_name}"


def log_event_usage(
    event_name: str,
    team_id: int,
    user_id: Optional[int] = None,
    source: str = "",
) -> None:
    """
    Logs an event usage metric to Kafka.

    Args:
        event_name: The name of the event to log.
        team_id: The ID of the team.
        user_id: The ID of the user. If not provided, defaults to "anonymous".
        source: Where the query came from, from `resolve_usage_source`.
    """
    if not team_id:
        raise ValueError("Team ID must not be empty")
    if not event_name:
        raise ValueError("Event name must not be empty")

    payload = {
        "instance_id": event_usage_instance_id(event_name),
        "metric_kind": source,
        "metric_name": "viewed",
        "team_id": team_id,
        "app_source_id": str(user_id) if user_id else "anonymous",
        "app_source": EVENT_USAGE_APP_SOURCE,
        "count": 1,
        "timestamp": format_clickhouse_timestamp(cast_timestamp_or_now(None)),
    }
    get_producer(topic=KAFKA_APP_METRICS2).produce(topic=KAFKA_APP_METRICS2, data=payload)


def log_property_usage(
    property_type: str,
    property_name: str,
    team_id: int,
    user_id: Optional[int] = None,
    group_type_index: Optional[int] = None,
    source: str = "",
) -> None:
    """
    Logs a property usage metric to Kafka.

    Args:
        property_type: PropertyDefinition-style type (event | person | group | session).
        property_name: The name of the property to log.
        team_id: The ID of the team.
        group_type_index: The group type index. Required for group properties.
        user_id: The ID of the user. If not provided, defaults to "anonymous".
        source: Where the query came from, from `resolve_usage_source`.
    """
    if not team_id:
        raise ValueError("Team ID must not be empty")
    if not property_type or not property_name:
        raise ValueError("Property type and name must not be empty")

    payload = {
        "instance_id": property_usage_instance_id(property_type, property_name, group_type_index),
        "metric_kind": source,
        "metric_name": "viewed",
        "team_id": team_id,
        "app_source_id": str(user_id) if user_id else "anonymous",
        "app_source": PROPERTY_USAGE_APP_SOURCE,
        "count": 1,
        "timestamp": format_clickhouse_timestamp(cast_timestamp_or_now(None)),
    }
    get_producer(topic=KAFKA_APP_METRICS2).produce(topic=KAFKA_APP_METRICS2, data=payload)


def log_event_usage_from_query_metadata(
    query_metadata: dict[str, Any],
    team_id: int,
    user_id: Optional[int] = None,
    log_properties: bool = True,
    source: str = "",
) -> None:
    """
    Logs event and property usage from query metadata.

    Args:
        query_metadata: The query metadata containing events and properties.
        team_id: The ID of the team.
        user_id: The ID of the user. If not provided, defaults to "anonymous".
        log_properties: Whether to log the property references. Events are always logged.
        source: Where the query came from, from `resolve_usage_source`.
    """
    if not query_metadata or not isinstance(query_metadata, dict):
        return

    events = query_metadata.get("events") or []
    if not isinstance(events, list):
        events = []
    for event_name in events[:MAX_EVENTS_LOGGED_PER_QUERY]:
        if not event_name:
            continue
        try:
            log_event_usage(
                event_name=event_name,
                team_id=team_id,
                user_id=user_id,
                source=source,
            )
        except Exception as e:
            # fail silently
            capture_exception(e)

    if not log_properties:
        return
    properties = query_metadata.get("properties") or []
    if not isinstance(properties, list):
        return
    for entry in properties[:MAX_PROPERTIES_LOGGED_PER_QUERY]:
        if not isinstance(entry, dict):
            continue
        property_type = entry.get("type")
        property_name = entry.get("name")
        if not property_type or not property_name:
            continue
        try:
            log_property_usage(
                property_type=property_type,
                property_name=property_name,
                team_id=team_id,
                user_id=user_id,
                group_type_index=entry.get("group_type_index"),
                source=source,
            )
        except Exception as e:
            # fail silently
            capture_exception(e)


def _usage_window_start(team: "Team") -> str:
    return relative_date_parse("30d", team.timezone_info).strftime("%Y-%m-%dT%H:%M:%S")


def fetch_most_used_event_names(team: "Team", *, limit: int, workload: Workload) -> list[str]:
    """The team's event names that queries referenced in the last 30 days, most used first."""
    rows = sync_execute(
        """
        SELECT instance_id
        FROM app_metrics2
        WHERE team_id = %(team_id)s
          AND app_source = %(app_source)s
          AND metric_name = 'viewed'
          AND timestamp >= toDateTime64(%(after)s, 6)
        GROUP BY instance_id
        ORDER BY sum(count) DESC, instance_id
        LIMIT %(limit)s
        """,
        {
            "team_id": team.pk,
            "app_source": EVENT_USAGE_APP_SOURCE,
            "after": _usage_window_start(team),
            "limit": limit,
        },
        team_id=team.pk,
        workload=workload,
    )
    return [instance_id.removeprefix("event:") for (instance_id,) in rows or []]


def fetch_event_property_usage(team: "Team", property_names: Sequence[str], *, workload: Workload) -> dict[str, int]:
    """How many times queries referenced each event property in the last 30 days. Unused names are left out."""
    if not property_names:
        return {}
    names_by_instance_id = {property_usage_instance_id("event", name): name for name in property_names}
    rows = sync_execute(
        """
        SELECT instance_id, sum(count)
        FROM app_metrics2
        WHERE team_id = %(team_id)s
          AND app_source = %(app_source)s
          AND metric_name = 'viewed'
          AND timestamp >= toDateTime64(%(after)s, 6)
          AND instance_id IN %(instance_ids)s
        GROUP BY instance_id
        """,
        {
            "team_id": team.pk,
            "app_source": PROPERTY_USAGE_APP_SOURCE,
            "after": _usage_window_start(team),
            "instance_ids": list(names_by_instance_id),
        },
        team_id=team.pk,
        workload=workload,
    )
    return {names_by_instance_id[instance_id]: int(total) for instance_id, total in rows or []}
