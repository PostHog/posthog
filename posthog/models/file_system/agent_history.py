from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

if TYPE_CHECKING:
    from posthog.models import Team, User

FRESH_SECONDS = 300
CACHE_SECONDS = 3600
REFRESH_SECONDS = 60
MAX_OBJECTS = 500


@frozen
class AgentFileAccess:
    type: str
    ref: str
    viewed_at: datetime
    view_days: tuple[date, ...]


@frozen
class AgentHistory:
    accesses: tuple[AgentFileAccess, ...] = ()
    checked_at: datetime | None = None


def _cache_key(team: Team, user: User) -> str:
    return f"file-system-agent-history:v1:{team.uuid}:{user.uuid}"


def get_agent_history(team: Team, user: User, *, wait: bool = False) -> AgentHistory:
    if settings.CLOUD_DEPLOYMENT != "US" or not user.distinct_id:
        return AgentHistory()
    key = _cache_key(team, user)
    history = AgentHistory()
    try:
        history = cache.get(key) or AgentHistory()
        if history.checked_at and timezone.now() - history.checked_at < timedelta(seconds=FRESH_SECONDS):
            return history
        if cache.add(f"{key}:refresh", True, timeout=REFRESH_SECONDS):
            if wait:
                return refresh_agent_history(team, user, on_request=True)
            from posthog.tasks.file_system import refresh_agent_history_task

            refresh_agent_history_task.delay(team.id, user.id)
        return history
    except Exception as error:
        capture_exception(error)
        return history


def refresh_agent_history(team: Team, user: User, *, on_request: bool = False) -> AgentHistory:
    from django.db.models import Q

    from posthog.hogql import ast
    from posthog.hogql.constants import HogQLGlobalSettings
    from posthog.hogql.query import execute_hogql_query

    from posthog.clickhouse.workload import Workload
    from posthog.models import Team

    key = _cache_key(team, user)
    if settings.CLOUD_DEPLOYMENT != "US" or not user.distinct_id:
        return AgentHistory()
    try:
        analytics_team = Team.objects.get(id=settings.LLM_ANALYTICS_INTERNAL_TEAM_ID)
        projects = list(Team.objects.filter(Q(id=team.id) | Q(parent_team_id=team.id)).values_list("id", "uuid"))
        result = execute_hogql_query(
            query=AGENT_HISTORY_QUERY,
            team=analytics_team,
            placeholders={
                "user": ast.Constant(value=user.distinct_id),
                "projects": ast.Tuple(
                    exprs=[
                        ast.Tuple(exprs=[ast.Constant(value=str(project_id)), ast.Constant(value=str(project_uuid))])
                        for project_id, project_uuid in projects
                    ]
                ),
                "since": ast.Constant(value=timezone.now() - timedelta(days=35)),
                "timezone": ast.Constant(value=team.timezone or "UTC"),
                "max_objects": ast.Constant(value=MAX_OBJECTS),
            },
            query_type="FileSystemAgentHistory",
            workload=Workload.ONLINE if on_request else Workload.OFFLINE,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        from products.product_analytics.backend.facade.models import Insight

        insight_ids = [ref for file_type, ref, *_ in result.results or [] if file_type == "insight" and ref.isdigit()]
        short_ids = dict(Insight.objects.filter(team_id=team.id, id__in=insight_ids).values_list("id", "short_id"))
        accesses = []
        for file_type, ref, viewed_at, dates in result.results or []:
            if file_type == "insight" and ref.isdigit():
                ref = short_ids.get(int(ref))
                if ref is None:
                    continue
            latest = datetime.fromisoformat(viewed_at) if isinstance(viewed_at, str) else viewed_at
            if timezone.is_naive(latest):
                latest = timezone.make_aware(latest, UTC)
            days = {date.fromisoformat(value) if isinstance(value, str) else value for value in dates}
            accesses.append(AgentFileAccess(type=file_type, ref=ref, viewed_at=latest, view_days=tuple(sorted(days))))
        history = AgentHistory(accesses=tuple(accesses), checked_at=timezone.now())
        cache.set(key, history, timeout=CACHE_SECONDS)
        cache.delete(f"{key}:refresh")
        return history
    except Exception as error:
        capture_exception(error)
        return cache.get(key) or AgentHistory()


AGENT_HISTORY_QUERY = r"""
WITH decoded AS (
    SELECT timestamp, span_name AS tool,
        coalesce(nullIf(JSONExtractString(toString(input_state)), ''), toString(input_state)) AS arguments,
        coalesce(nullIf(JSONExtractString(toString(output_state)), ''), toString(output_state)) AS result
    FROM posthog.ai_events
    WHERE event = '$ai_span' AND timestamp >= {since}
        AND distinct_id = {user}
        AND (toString(properties.$mcp_project_id), toString(properties.$mcp_project_uuid)) IN {projects}
        AND properties.$mcp_region = 'us'
        AND coalesce(toString(properties.$ai_is_error), 'true') IN ('false', '0')
        AND coalesce(toString(properties.is_impersonated), 'false') IN ('false', '0')
        AND coalesce(toString(properties.suppress_analytics), 'false') IN ('false', '0')
        AND trace_id IN (
            SELECT toString(properties.$ai_trace_id)
            FROM events
            WHERE event = '$ai_span' AND timestamp >= {since}
                AND distinct_id = {user}
                AND (toString(properties.$mcp_project_id), toString(properties.$mcp_project_uuid)) IN {projects}
                AND properties.$mcp_region = 'us'
            GROUP BY properties.$ai_trace_id
            ORDER BY max(timestamp) DESC
            LIMIT 1000
        )
        AND match(span_name, '^(feature-flag-|create-feature-flag$|update-feature-flag$|insight-|dashboard-|experiment-|canvas-)')
        AND NOT match(span_name, '(get-all|list|delete|catalog)(-|$)')
), payloads AS (
    SELECT *, if(JSONHas(result, 'content'), JSONExtractString(result, 'content', 1, 'text'), result) AS wrapped
    FROM decoded
), objects AS (
    SELECT *, if(position(wrapped, '<dashboard-reference') > 0,
        extract(wrapped, '(?s)<dashboard-reference[^>]*>[[:space:]]*(.*?)[[:space:]]*</dashboard-reference>'), wrapped) AS object
    FROM payloads
), accesses AS (
    SELECT timestamp,
        multiIf(position(tool, 'feature-flag') > 0, 'feature_flag', startsWith(tool, 'insight-'), 'insight',
            startsWith(tool, 'dashboard-'), 'dashboard', startsWith(tool, 'experiment-'), 'experiment', 'canvas') AS type,
        coalesce(nullIf(JSONExtractString(object, 'short_id'), ''),
            nullIf(extract(object, '(?m)^short_id: ([a-zA-Z0-9]{8})'), ''),
            nullIf(JSONExtractString(arguments, 'short_id'), ''),
            nullIf(replaceAll(JSONExtractRaw(arguments, 'id'), '"', ''), ''),
            nullIf(JSONExtractString(arguments, 'canvas_id'), ''),
            nullIf(JSONExtractString(arguments, 'canvasId'), ''),
            nullIf(replaceAll(JSONExtractRaw(arguments, 'experiment_id'), '"', ''), ''),
            nullIf(replaceAll(JSONExtractRaw(arguments, 'experimentId'), '"', ''), ''),
            nullIf(replaceAll(JSONExtractRaw(object, 'id'), '"', ''), ''),
            nullIf(extract(object, '(?m)^id: ([0-9]+)'), '')) AS ref
    FROM objects
)
SELECT type, ref, max(timestamp) AS latest_access, groupUniqArray(toDate(toTimeZone(timestamp, {timezone}))) AS use_days
FROM accesses
WHERE ref IS NOT NULL AND ref != '' AND ref != '[redacted]' AND length(ref) <= 200
GROUP BY type, ref
ORDER BY latest_access DESC
LIMIT {max_objects}
"""
