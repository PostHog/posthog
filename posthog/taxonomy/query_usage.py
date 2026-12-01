import uuid
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db.models import TextChoices

from clickhouse_driver.errors import NetworkError, SocketTimeoutError
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema_field
from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from rest_framework.request import Request

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.errors import ClickHouseAtCapacity, ClickHouseQueryMemoryLimitExceeded, ClickHouseQueryTimeOut

if TYPE_CHECKING:
    from posthog.models import Team

QUERY_USAGE_WINDOW_DAYS = 30
# Usage comes back with the definition, so a slow read must not hold the page. On a timeout the counts are left out.
QUERY_USAGE_MAX_EXECUTION_SECONDS = 5
# max_execution_time stops only the server, so a stalled connection would otherwise hold the request.
QUERY_USAGE_SOCKET_TIMEOUT_SECONDS = QUERY_USAGE_MAX_EXECUTION_SECONDS + 2
QUERY_USAGE_UNAVAILABLE_ERRORS = (
    ClickHouseQueryTimeOut,
    ClickHouseAtCapacity,
    ClickHouseQueryMemoryLimitExceeded,
    NetworkError,
    SocketTimeoutError,
)
# A usage row just before the previous window proves that tracking was on for all of it, so its total is not partial.
COVERAGE_LOOKBACK_DAYS = 7
COVERAGE_CACHE_TTL_SECONDS = 24 * 60 * 60
QUERY_USAGE_CONTEXT_KEY = "query_usage_by_id"
# Above this many matching definitions a list refuses to sort by query usage, and asks for a narrower filter.
MAX_DEFINITIONS_FOR_USAGE_ORDERING = 250_000


class DefinitionInclude(TextChoices):
    QUERY_USAGE = "query_usage", "Query usage"


INCLUDE_PARAMETER = OpenApiParameter(
    "include",
    OpenApiTypes.STR,
    location=OpenApiParameter.QUERY,
    required=False,
    many=True,
    enum=DefinitionInclude.values,
    description=(
        "Extra data to compute for each definition. `query_usage` adds how often queries used the definition in the "
        "last 30 days. Pass values as repeated or comma-separated parameters."
    ),
)


def requested_includes(request: Request) -> set[DefinitionInclude]:
    values = {value.strip() for raw in request.query_params.getlist("include") for value in raw.split(",")}
    return {DefinitionInclude(value) for value in values if value in DefinitionInclude.values}


@frozen
class QueryUsageWindows:
    current_start: datetime
    previous_start: datetime
    previous_end: datetime
    coverage_start: datetime
    days: tuple[date, ...]


@frozen
class QueryUsageDay:
    date: date
    count: int


@frozen
class QueryUsage:
    total: int
    previous_total: int | None
    daily: tuple[QueryUsageDay, ...]
    tracked_since: date | None = None


class QueryUsageOrdering(TextChoices):
    MOST_QUERIED = "-query_usage", "Most queried first"
    LEAST_QUERIED = "query_usage", "Least queried first"


class QueryUsageUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "query_usage_unavailable"
    default_detail = "Couldn't load query counts to sort by. Try again in a moment, or sort by name."


class TooManyDefinitionsToOrderByUsage(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "too_many_definitions_to_order_by_usage"
    default_detail = "There are too many definitions to sort by queries. Search or filter the list, then sort again."


@frozen
class UsedDefinition:
    id: uuid.UUID
    name: str
    count: int


@frozen
class UsagePagePlan:
    used: tuple[UsedDefinition, ...]
    unused_offset: int
    unused_limit: int
    unused_first: bool


def plan_usage_page(
    ordering: QueryUsageOrdering, used: Sequence[UsedDefinition], total: int, offset: int, limit: int
) -> UsagePagePlan:
    """Splits one page of a list sorted by query usage between definitions with queries and those without.

    Definitions with queries are few, so they are sorted here by count. Definitions without queries are most of a large
    project, so the database pages them by name. `total` counts every matching definition, so `total - len(used)` of
    them have no queries. Ties sort by name and then id, so each row has one stable position across pages.
    """
    unused_total = max(0, total - len(used))
    if ordering == QueryUsageOrdering.MOST_QUERIED:
        ranked = sorted(used, key=lambda row: (-row.count, row.name, str(row.id)))
        page_used = ranked[offset : offset + limit]
        unused_offset = max(0, offset - len(ranked))
        unused_limit = max(0, min(limit - len(page_used), unused_total - unused_offset))
        return UsagePagePlan(
            used=tuple(page_used), unused_offset=unused_offset, unused_limit=unused_limit, unused_first=False
        )

    ranked = sorted(used, key=lambda row: (row.count, row.name, str(row.id)))
    unused_limit = max(0, min(limit, unused_total - offset))
    used_offset = max(0, offset - unused_total)
    page_used = ranked[used_offset : used_offset + limit - unused_limit]
    return UsagePagePlan(used=tuple(page_used), unused_offset=offset, unused_limit=unused_limit, unused_first=True)


def query_usage_windows(now: datetime, timezone: ZoneInfo) -> QueryUsageWindows:
    """The current window is the last 30 whole days in the team's timezone, with today still in progress.

    The previous window ends at the same time of day 30 days earlier, so both windows cover the same length of time
    and the comparison does not shrink while today fills up.
    """
    local_now = now.astimezone(timezone)
    first_day = local_now.date() - timedelta(days=QUERY_USAGE_WINDOW_DAYS - 1)
    previous_start = datetime.combine(first_day - timedelta(days=QUERY_USAGE_WINDOW_DAYS), time.min, tzinfo=timezone)
    return QueryUsageWindows(
        current_start=datetime.combine(first_day, time.min, tzinfo=timezone),
        previous_start=previous_start,
        previous_end=local_now - timedelta(days=QUERY_USAGE_WINDOW_DAYS),
        coverage_start=previous_start - timedelta(days=COVERAGE_LOOKBACK_DAYS),
        days=tuple(first_day + timedelta(days=offset) for offset in range(QUERY_USAGE_WINDOW_DAYS)),
    )


def summarize_query_usage(
    daily_counts: Iterable[tuple[date, int]],
    windows: QueryUsageWindows,
    previous_total: int | None,
    tracked_since: date | None = None,
) -> QueryUsage:
    """Fills the 30 days of the current window. Days without a count get zero."""
    current: dict[date, int] = {}
    for day, count in daily_counts:
        current[day] = current.get(day, 0) + count
    daily = tuple(QueryUsageDay(date=day, count=current.get(day, 0)) for day in windows.days)
    return QueryUsage(
        total=sum(day.count for day in daily),
        previous_total=previous_total,
        daily=daily,
        tracked_since=tracked_since,
    )


def fetch_query_usage(
    team: "Team",
    app_source: str,
    instance_ids: Sequence[str],
    *,
    with_previous: bool,
    now: datetime | None = None,
) -> dict[str, QueryUsage] | None:
    """Query usage for each app_metrics2 instance id. Returns None when ClickHouse is too slow or busy to answer."""
    if not instance_ids:
        return {}
    windows = query_usage_windows(now or datetime.now(UTC), team.timezone_info)
    unique_ids = list(dict.fromkeys(instance_ids))
    try:
        current_rows = sync_execute(
            """
            SELECT instance_id, toDate(timestamp, %(timezone)s) AS day, sum(count)
            FROM app_metrics2
            WHERE team_id = %(team_id)s
              AND app_source = %(app_source)s
              AND metric_name = 'viewed'
              AND instance_id IN %(instance_ids)s
              AND timestamp >= toDateTime64(%(current_start)s, 6, 'UTC')
            GROUP BY instance_id, day
            """,
            {
                "team_id": team.pk,
                "app_source": app_source,
                "instance_ids": unique_ids,
                "timezone": str(windows.current_start.tzinfo),
                "current_start": _clickhouse_datetime(windows.current_start),
            },
            settings={"max_execution_time": QUERY_USAGE_MAX_EXECUTION_SECONDS},
            team_id=team.pk,
            workload=Workload.ONLINE,
            send_receive_timeout=QUERY_USAGE_SOCKET_TIMEOUT_SECONDS,
        )
    except QUERY_USAGE_UNAVAILABLE_ERRORS:
        return None
    previous_totals: dict[str, int] | None = None
    if with_previous:
        with suppress(*QUERY_USAGE_UNAVAILABLE_ERRORS):
            if _previous_window_covered(team, app_source, windows):
                previous_totals = _fetch_previous_totals(team, app_source, unique_ids, windows)
    tracked_since = None
    with suppress(*QUERY_USAGE_UNAVAILABLE_ERRORS):
        tracked_since = _tracked_since(team, app_source, windows)

    daily_counts: dict[str, list[tuple[date, int]]] = {instance_id: [] for instance_id in unique_ids}
    for instance_id, day, count in current_rows or []:
        if instance_id in daily_counts:
            daily_counts[instance_id].append((day, int(count)))
    return {
        instance_id: summarize_query_usage(
            counts,
            windows,
            previous_totals.get(instance_id, 0) if previous_totals is not None else None,
            tracked_since,
        )
        for instance_id, counts in daily_counts.items()
    }


def fetch_query_usage_totals(
    team: "Team", app_source: str, instance_id_prefix: str, *, now: datetime | None = None
) -> dict[str, int] | None:
    """Current-window totals of every instance id that starts with the prefix and has usage.

    Sorting a list by usage needs the count of every definition with queries, not only of the rows on one page.
    Returns None when ClickHouse is too slow or busy to answer. Refuses the sort when too many definitions have usage,
    because every name goes to Postgres with the page statements.
    """
    windows = query_usage_windows(now or datetime.now(UTC), team.timezone_info)
    try:
        rows = sync_execute(
            """
            SELECT instance_id, sum(count)
            FROM app_metrics2
            WHERE team_id = %(team_id)s
              AND app_source = %(app_source)s
              AND metric_name = 'viewed'
              AND startsWith(instance_id, %(prefix)s)
              AND timestamp >= toDateTime64(%(current_start)s, 6, 'UTC')
            GROUP BY instance_id
            HAVING sum(count) > 0
            LIMIT %(row_limit)s
            """,
            {
                "team_id": team.pk,
                "app_source": app_source,
                "prefix": instance_id_prefix,
                "current_start": _clickhouse_datetime(windows.current_start),
                "row_limit": MAX_DEFINITIONS_FOR_USAGE_ORDERING + 1,
            },
            settings={"max_execution_time": QUERY_USAGE_MAX_EXECUTION_SECONDS},
            team_id=team.pk,
            workload=Workload.ONLINE,
            send_receive_timeout=QUERY_USAGE_SOCKET_TIMEOUT_SECONDS,
        )
    except QUERY_USAGE_UNAVAILABLE_ERRORS:
        return None
    if len(rows or []) > MAX_DEFINITIONS_FOR_USAGE_ORDERING:
        raise TooManyDefinitionsToOrderByUsage()
    # Query text can reference a name with a NUL byte, which no definition has and Postgres refuses as a parameter.
    return {instance_id: int(total) for instance_id, total in rows or [] if "\x00" not in instance_id}


def query_usage_by_definition_id(
    team: "Team", app_source: str, instance_id_by_definition_id: Mapping[str, str], *, with_previous: bool
) -> dict[str, QueryUsage]:
    """Usage keyed by definition id, the shape `QueryUsageFieldMixin` reads. Empty when the counts timed out."""
    usage = fetch_query_usage(
        team, app_source, list(instance_id_by_definition_id.values()), with_previous=with_previous
    )
    if usage is None:
        return {}
    return {
        definition_id: usage[instance_id]
        for definition_id, instance_id in instance_id_by_definition_id.items()
        if instance_id in usage
    }


def _clickhouse_datetime(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _fetch_previous_totals(
    team: "Team", app_source: str, instance_ids: list[str], windows: QueryUsageWindows
) -> dict[str, int]:
    rows = sync_execute(
        """
        SELECT instance_id, sum(count)
        FROM app_metrics2
        WHERE team_id = %(team_id)s
          AND app_source = %(app_source)s
          AND metric_name = 'viewed'
          AND instance_id IN %(instance_ids)s
          AND timestamp >= toDateTime64(%(previous_start)s, 6, 'UTC')
          AND timestamp < toDateTime64(%(previous_end)s, 6, 'UTC')
        GROUP BY instance_id
        """,
        {
            "team_id": team.pk,
            "app_source": app_source,
            "instance_ids": instance_ids,
            "previous_start": _clickhouse_datetime(windows.previous_start),
            "previous_end": _clickhouse_datetime(windows.previous_end),
        },
        settings={"max_execution_time": QUERY_USAGE_MAX_EXECUTION_SECONDS},
        team_id=team.pk,
        workload=Workload.ONLINE,
        send_receive_timeout=QUERY_USAGE_SOCKET_TIMEOUT_SECONDS,
    )
    return {instance_id: int(total) for instance_id, total in rows or []}


def _previous_window_covered(team: "Team", app_source: str, windows: QueryUsageWindows) -> bool:
    # The answer depends only on the project, the source and the window, so one lookup serves every definition.
    cache_key = f"query_usage_coverage:v1:{team.pk}:{app_source}:{windows.previous_start.date().isoformat()}"
    cached = cache.get(cache_key)
    if isinstance(cached, bool):
        return cached
    rows = sync_execute(
        """
        SELECT 1
        FROM app_metrics2
        WHERE team_id = %(team_id)s
          AND app_source = %(app_source)s
          AND metric_name = 'viewed'
          AND timestamp >= toDateTime64(%(coverage_start)s, 6, 'UTC')
          AND timestamp < toDateTime64(%(previous_start)s, 6, 'UTC')
        LIMIT 1
        """,
        {
            "team_id": team.pk,
            "app_source": app_source,
            "coverage_start": _clickhouse_datetime(windows.coverage_start),
            "previous_start": _clickhouse_datetime(windows.previous_start),
        },
        settings={"max_execution_time": QUERY_USAGE_MAX_EXECUTION_SECONDS},
        team_id=team.pk,
        workload=Workload.ONLINE,
        send_receive_timeout=QUERY_USAGE_SOCKET_TIMEOUT_SECONDS,
    )
    covered = bool(rows)
    cache.set(cache_key, covered, timeout=COVERAGE_CACHE_TTL_SECONDS)
    return covered


def _tracked_since(team: "Team", app_source: str, windows: QueryUsageWindows) -> date | None:
    """The first local day with usage when tracking started inside the current window, otherwise None.

    A project whose tracking started 10 days ago has at most 10 days of counts, so the totals are not 30-day totals yet.
    """
    cache_key = f"query_usage_tracked_since:v1:{team.pk}:{app_source}:{windows.current_start.date().isoformat()}"
    cached = cache.get(cache_key)
    if isinstance(cached, dict):
        return date.fromisoformat(cached["day"]) if cached["day"] else None
    params = {
        "team_id": team.pk,
        "app_source": app_source,
        "timezone": str(windows.current_start.tzinfo),
        "current_start": _clickhouse_datetime(windows.current_start),
    }
    # Any usage before the window means tracking was on, however long the project then went without queries.
    started_before_window = sync_execute(
        """
        SELECT 1
        FROM app_metrics2
        WHERE team_id = %(team_id)s
          AND app_source = %(app_source)s
          AND metric_name = 'viewed'
          AND timestamp < toDateTime64(%(current_start)s, 6, 'UTC')
        LIMIT 1
        """,
        params,
        settings={"max_execution_time": QUERY_USAGE_MAX_EXECUTION_SECONDS},
        team_id=team.pk,
        workload=Workload.ONLINE,
        send_receive_timeout=QUERY_USAGE_SOCKET_TIMEOUT_SECONDS,
    )
    tracked_since = None
    if not started_before_window:
        rows = sync_execute(
            """
            SELECT toDate(min(timestamp), %(timezone)s), count()
            FROM app_metrics2
            WHERE team_id = %(team_id)s
              AND app_source = %(app_source)s
              AND metric_name = 'viewed'
              AND timestamp >= toDateTime64(%(current_start)s, 6, 'UTC')
            """,
            params,
            settings={"max_execution_time": QUERY_USAGE_MAX_EXECUTION_SECONDS},
            team_id=team.pk,
            workload=Workload.ONLINE,
            send_receive_timeout=QUERY_USAGE_SOCKET_TIMEOUT_SECONDS,
        )
        first_day, row_count = rows[0] if rows else (None, 0)
        tracked_since = first_day if row_count else None
    cache.set(
        cache_key, {"day": tracked_since.isoformat() if tracked_since else None}, timeout=COVERAGE_CACHE_TTL_SECONDS
    )
    return tracked_since


class QueryUsageDaySerializer(serializers.Serializer):
    date = serializers.DateField(help_text="Day in the project's timezone.")
    count = serializers.IntegerField(help_text="Query executions on this day.")


class QueryUsageSerializer(serializers.Serializer):
    total = serializers.IntegerField(
        help_text=(
            "Query executions that referenced this definition in the last 30 days, including cached insight views. "
            "The window starts at midnight 29 days ago in the project's timezone and includes today."
        )
    )
    previous_total = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Query executions in the 30 days before that window, up to the same time of day as now. "
            "Null on list responses, and when usage tracking did not cover that whole period."
        ),
    )
    daily = QueryUsageDaySerializer(
        many=True,
        help_text="Query executions per day for the last 30 days, oldest first. The last day is today and is still in progress.",
    )
    tracked_since = serializers.DateField(
        allow_null=True,
        help_text=(
            "First day with usage tracking, when tracking for this project started inside the 30-day window. "
            "The counts then cover only the days since. Null when they cover all 30 days."
        ),
    )


class QueryUsageFieldMixin(serializers.Serializer):
    query_usage = serializers.SerializerMethodField(
        help_text=(
            "How often queries used this definition in the last 30 days. Only computed when the request passes "
            "`include=query_usage`, and null when it doesn't or when the counts could not be loaded in time."
        )
    )

    @extend_schema_field(QueryUsageSerializer(allow_null=True))
    def get_query_usage(self, instance: Any) -> dict[str, Any] | None:
        usage_by_id: Mapping[str, QueryUsage] | None = self.context.get(QUERY_USAGE_CONTEXT_KEY)
        usage = usage_by_id.get(str(instance.id)) if usage_by_id is not None else None
        return QueryUsageSerializer(usage).data if usage is not None else None
