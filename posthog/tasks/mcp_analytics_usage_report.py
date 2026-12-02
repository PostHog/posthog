from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.cache import cache

import structlog
import posthoganalytics
from celery import Task, shared_task
from dateutil import parser
from retry import retry

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.constants import MCP_EVENT_NAME_PREFIX
from posthog.exceptions_capture import capture_exception
from posthog.logging.timing import timed_log
from posthog.models.event.new_events_schema import events_read_table, use_new_events_schema
from posthog.models.property.util import get_property_string_expr
from posthog.models.team.team import Team
from posthog.tasks.ai_observability_usage_report import (
    AI_OBSERVABILITY_USAGE_REPORT_TASK_KWARGS,
    CH_AI_OBSERVABILITY_SETTINGS,
    QUERY_RETRIES,
    QUERY_RETRY_BACKOFF,
    QUERY_RETRY_DELAY,
    REPORT_STAMP_OFFSET,
    REPORTED_LOOKUP_WINDOW,
    _is_final_attempt,
    _merge_map_breakdowns,
    get_ph_client,
    internal_reporting_team_id,
)
from posthog.tasks.report_utils import capture_event
from posthog.utils import DayRange, get_instance_region, get_previous_day

logger = structlog.get_logger(__name__)

MCP_ANALYTICS_USAGE_EVENT = "mcp analytics usage"
MCP_ANALYTICS_USAGE_FAILURE_EVENT = "mcp analytics usage report failure"
DISABLE_FLAG = "mcp-analytics-disable-usage-reports"
CELERY_TASK_ID = "posthog.tasks.mcp_analytics_usage_report.send_mcp_analytics_usage_reports"
# Outlives redelivery and retries of one run. Past it, only the internal-project lookup guards a rerun.
DISPATCH_CLAIM_TIMEOUT_SECONDS = int(timedelta(days=1).total_seconds())
# Breakdown values come from customer events, so each team keeps its top values, truncated.
BREAKDOWN_TOP_N = 100
BREAKDOWN_LABEL_MAX_LENGTH = 200

TOOL_CALL_EVENT = "$mcp_tool_call"
COUNTED_EVENTS = [TOOL_CALL_EVENT, "$mcp_tools_list", "$mcp_missing_capability", "$mcp_initialize"]

PropertyReader = Callable[[str], str]


def _property_reader(use_new: bool) -> PropertyReader:
    # `$mcp_` keys have no property group, so this reads the materialized column or the JSON blob.
    def read(name: str) -> str:
        return get_property_string_expr("events", name, f"'{name}'", "properties", use_new_events_schema=use_new)[0]

    return read


def _execute(query: str, params: dict[str, Any], name: str, team_id: int | None = None) -> list[tuple]:
    with tags_context(
        product=Product.MCP_ANALYTICS,
        feature=Feature.USAGE_REPORT,
        kind="celery",
        id=CELERY_TASK_ID,
        name=name,
        workload=Workload.OFFLINE.value,
    ):
        return sync_execute(
            query, params, workload=Workload.OFFLINE, team_id=team_id, settings=CH_AI_OBSERVABILITY_SETTINGS
        )


def _effective_tool_expr(prop: PropertyReader) -> str:
    # Raw-SQL copy of EFFECTIVE_TOOL_SQL in products/mcp_analytics/backend/hogql_queries/base.py, which is HogQL.
    return f"""coalesce(
        nullIf({prop("$mcp_exec_tool_call_name")}, ''),
        if({prop("$mcp_tool_name")} = 'exec' AND {prop("$mcp_exec_verb")} = 'call',
           nullIf(nullIf({prop("$mcp_exec_target_tool")}, ''), 'unrecognized'), NULL),
        {prop("$mcp_tool_name")}
    )"""


def _count_columns(prop: PropertyReader) -> dict[str, str]:
    """Report property name to its ClickHouse aggregate, in SELECT order."""
    is_tool_call = f"event = '{TOOL_CALL_EVENT}'"
    is_error = f"{prop('$mcp_is_error')} = 'true'"
    session = prop("$session_id")
    server = prop("$mcp_server_name")
    return {
        "mcp_tool_call_count": f"countIf({is_tool_call})",
        "mcp_tool_call_with_intent_count": f"countIf({is_tool_call} AND {prop('$mcp_intent')} != '')",
        "mcp_tool_call_intent_from_context_count": f"countIf({is_tool_call} AND {prop('$mcp_intent_source')} = 'context_parameter')",
        "mcp_tool_call_intent_inferred_count": f"countIf({is_tool_call} AND {prop('$mcp_intent_source')} = 'inferred')",
        "mcp_tool_call_with_session_count": f"countIf({is_tool_call} AND {session} != '')",
        # Both MCP SDKs set distinct_id to the identified user, else a session ID, else 'anonymous'.
        "mcp_tool_call_identified_count": f"countIf({is_tool_call} AND distinct_id != 'anonymous' AND distinct_id != {session} AND distinct_id != {prop('$mcp_session_id')})",
        "mcp_tool_call_with_conversation_count": f"countIf({is_tool_call} AND {prop('$mcp_conversation_id')} != '')",
        "mcp_tool_call_with_client_count": f"countIf({is_tool_call} AND {prop('$mcp_client_name')} != '')",
        "mcp_tool_call_with_parameters_count": f"countIf({is_tool_call} AND {prop('$mcp_parameters')} != '')",
        "mcp_tool_call_error_count": f"countIf({is_tool_call} AND {is_error})",
        "mcp_tool_call_with_error_type_count": f"countIf({is_tool_call} AND {is_error} AND {prop('$mcp_error_type')} != '')",
        "mcp_missing_capability_count": "countIf(event = '$mcp_missing_capability')",
        "mcp_tools_list_count": "countIf(event = '$mcp_tools_list')",
        "mcp_initialize_count": "countIf(event = '$mcp_initialize')",
        # Distinct counts are per team. The org report sums them, so a value seen in two teams counts twice.
        "mcp_distinct_tools_called": f"uniqIf(tool, {is_tool_call} AND tool != '')",
        "mcp_distinct_servers": f"uniqIf({server}, {is_tool_call} AND {server} != '')",
        "mcp_distinct_users": f"uniqIf(distinct_id, {is_tool_call})",
        "mcp_distinct_sessions": f"uniqIf({session}, {is_tool_call} AND {session} != '')",
    }


COUNT_KEYS = list(_count_columns(lambda name: "").keys())


def _breakdown_columns(prop: PropertyReader) -> dict[str, str]:
    lib = prop("$lib")
    return {
        "mcp_client_breakdown": prop("$mcp_client_name"),
        "mcp_server_breakdown": prop("$mcp_server_name"),
        "mcp_protocol_version_breakdown": prop("$mcp_protocol_version"),
        "mcp_lib_breakdown": lib,
        "mcp_lib_version_breakdown": f"if({lib} != '', concat({lib}, '@', {prop('$lib_version')}), '')",
    }


BREAKDOWN_KEYS = list(_breakdown_columns(lambda name: "").keys())


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_mcp_events(begin: datetime, end: datetime) -> list[int]:
    query = f"""
        SELECT DISTINCT team_id
        FROM {events_read_table(use_new_events_schema(None))}
        WHERE startsWith(event, %(event_prefix)s)
          AND timestamp >= %(begin)s
          AND timestamp < %(end)s
    """
    rows = _execute(
        query, {"event_prefix": MCP_EVENT_NAME_PREFIX, "begin": begin, "end": end}, "Get teams with MCP events"
    )
    return [row[0] for row in rows]


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_mcp_counts(begin: datetime, end: datetime, team_ids: list[int]) -> dict[int, dict[str, int]]:
    use_new = use_new_events_schema(None)
    prop = _property_reader(use_new)
    columns = _count_columns(prop)
    # One unsplit scan: per-team distinct counts cannot be summed across time splits.
    query = f"""
        WITH {_effective_tool_expr(prop)} AS tool
        SELECT team_id, {", ".join(columns.values())}
        FROM {events_read_table(use_new)}
        WHERE team_id IN %(team_ids)s
          AND event IN %(events)s
          AND timestamp >= %(begin)s
          AND timestamp < %(end)s
        GROUP BY team_id
    """
    rows = _execute(
        query,
        {"team_ids": team_ids, "events": COUNTED_EVENTS, "begin": begin, "end": end},
        "Get MCP instrumentation counts",
    )
    return {row[0]: dict(zip(columns, row[1:])) for row in rows}


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_mcp_breakdowns(begin: datetime, end: datetime, team_ids: list[int]) -> dict[int, dict[str, dict[str, int]]]:
    use_new = use_new_events_schema(None)
    dimensions = ", ".join(f"('{key}', {expr})" for key, expr in _breakdown_columns(_property_reader(use_new)).items())
    query = f"""
        SELECT team_id, dimension.1 AS breakdown, left(dimension.2, %(max_length)s) AS label, count() AS calls
        FROM {events_read_table(use_new)}
        ARRAY JOIN [{dimensions}] AS dimension
        WHERE team_id IN %(team_ids)s
          AND event = %(event)s
          AND timestamp >= %(begin)s
          AND timestamp < %(end)s
          AND trim(label) != ''
        GROUP BY team_id, breakdown, label
        ORDER BY calls DESC, label
        LIMIT %(top_n)s BY team_id, breakdown
    """
    rows = _execute(
        query,
        {
            "team_ids": team_ids,
            "event": TOOL_CALL_EVENT,
            "begin": begin,
            "end": end,
            "max_length": BREAKDOWN_LABEL_MAX_LENGTH,
            "top_n": BREAKDOWN_TOP_N,
        },
        "Get MCP breakdowns",
    )
    breakdowns: dict[int, dict[str, dict[str, int]]] = {}
    for team_id, breakdown, label, calls in rows:
        breakdowns.setdefault(team_id, {}).setdefault(breakdown, {})[label] = calls
    return breakdowns


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_organizations_already_reported(period_start: datetime, internal_team_id: int) -> set[str]:
    """Organization ids that already have a report for the period. Same lookup as the AIO report."""
    use_new = use_new_events_schema(internal_team_id)
    prop = _property_reader(use_new)
    query = f"""
        SELECT DISTINCT {prop("organization_id")} AS organization_id
        FROM {events_read_table(use_new)}
        WHERE team_id = %(team_id)s
          AND event = %(event)s
          AND timestamp >= %(window_start)s
          AND timestamp < %(window_end)s
          AND toDate(parseDateTimeBestEffortOrNull({prop("period_start")})) = toDate(%(period_start)s)
          AND organization_id != ''
    """
    rows = _execute(
        query,
        {
            "team_id": internal_team_id,
            "event": MCP_ANALYTICS_USAGE_EVENT,
            "window_start": period_start,
            "window_end": period_start + REPORTED_LOOKUP_WINDOW,
            "period_start": period_start,
        },
        "Get organizations already reported",
        team_id=internal_team_id,
    )
    return {row[0] for row in rows}


def _get_all_mcp_analytics_reports(*, period: DayRange) -> dict[str, dict[str, Any]]:
    team_ids = get_teams_with_mcp_events(period.start, period.end)
    if not team_ids:
        return {}

    counts = get_mcp_counts(period.start, period.end, team_ids)
    breakdowns = get_mcp_breakdowns(period.start, period.end, team_ids)

    reports: dict[str, dict[str, Any]] = {}
    for team in Team.objects.filter(id__in=team_ids).select_related("organization").order_by("id"):
        org_id = str(team.organization_id)
        report = reports.setdefault(
            org_id,
            {
                "organization_id": org_id,
                "organization_name": team.organization.name,
                "period_start": period.start.isoformat(),
                "period_end": period.end.isoformat(),
                "teams": [],
                **dict.fromkeys(COUNT_KEYS, 0),
                **{key: {} for key in BREAKDOWN_KEYS},
            },
        )
        report["teams"].append(team.id)
        for key, value in counts.get(team.id, {}).items():
            report[key] += value
        for key, value in breakdowns.get(team.id, {}).items():
            _merge_map_breakdowns(report[key], value)

    return reports


@shared_task(
    name="posthog.tasks.mcp_analytics_usage_report.capture_mcp_analytics_report",
    max_retries=3,
    bind=True,
    **AI_OBSERVABILITY_USAGE_REPORT_TASK_KWARGS,
)
def capture_mcp_analytics_report(
    self: Task, *, organization_id: str, report_dict: dict[str, Any], at_date: str | None = None
) -> None:
    if settings.OPT_OUT_CAPTURE:
        return
    try:
        event_uuid = capture_event(
            pha_client=get_ph_client(),
            name=MCP_ANALYTICS_USAGE_EVENT,
            organization_id=organization_id,
            properties=report_dict,
            timestamp=at_date,
        )
        # The sync client returns None instead of raising once its send retries are spent.
        if event_uuid is None:
            raise RuntimeError("MCP analytics usage report was not delivered")
    except Exception as err:
        log = logger.error if _is_final_attempt(self) else logger.warning
        log(
            "[MCP Usage Error] MCP analytics usage report capture failed",
            organization_id=organization_id,
            event_source="mcp_analytics_usage_report",
            exc_info=True,
        )
        try:
            capture_event(
                pha_client=get_ph_client(),
                name=MCP_ANALYTICS_USAGE_FAILURE_EVENT,
                organization_id=organization_id,
                properties={"error": str(err)},
            )
        except Exception:
            log(
                "[MCP Usage Error] Failed to capture the failure event",
                organization_id=organization_id,
                event_source="mcp_analytics_usage_report",
                exc_info=True,
            )
        raise


@shared_task(
    name="posthog.tasks.mcp_analytics_usage_report.send_mcp_analytics_usage_reports",
    max_retries=3,
    bind=True,
    **AI_OBSERVABILITY_USAGE_REPORT_TASK_KWARGS,
)
def send_mcp_analytics_usage_reports(
    self: Task,
    dry_run: bool = False,
    at: str | None = None,
    organization_ids: list[str] | None = None,
) -> None:
    # get_ph_client builds its own client, which ignores the opt-out apps.py sets on the module client.
    if settings.OPT_OUT_CAPTURE or posthoganalytics.feature_enabled(DISABLE_FLAG, "internal_billing_events"):
        logger.warning("MCP analytics usage reports are disabled", at=at)
        return

    period = get_previous_day(at=parser.parse(at) if at else None)
    query_time_start = datetime.now(UTC)

    try:
        # Runs on every run type: a redelivered scheduled run carries no date and would emit twice.
        # Only the region that hosts the internal project can read reports back, so elsewhere it skips nothing.
        internal_team_id = internal_reporting_team_id()
        organizations_to_skip = (
            get_organizations_already_reported(period.start, internal_team_id) if internal_team_id else set()
        )
        org_reports = _get_all_mcp_analytics_reports(period=period)
    except Exception as err:
        log = logger.error if _is_final_attempt(self) else logger.warning
        log(
            "[MCP Usage Error] usage report run failed",
            error=str(err),
            period_start=period.start.isoformat(),
            retries=self.request.retries,
            event_source="mcp_analytics_usage_report",
            exc_info=True,
        )
        raise

    org_reports = {
        org_id: report
        for org_id, report in org_reports.items()
        if org_id not in organizations_to_skip and (not organization_ids or org_id in organization_ids)
    }
    logger.info(
        "Gathered MCP analytics usage reports",
        org_count=len(org_reports),
        already_reported_org_count=len(organizations_to_skip),
        query_seconds=(datetime.now(UTC) - query_time_start).total_seconds(),
    )

    if dry_run:
        return

    # Stamped at the end of the covered day, so backfills and retries land on the right chart day.
    report_timestamp = (period.start + REPORT_STAMP_OFFSET).isoformat()
    triggered_by = "manual" if (at or organization_ids) else "scheduled"
    total_orgs_sent = 0
    failed_org_ids: list[str] = []

    for org_id, report in org_reports.items():
        # The lookup above sees no EU emissions and none still being ingested, so a redelivered or retried run
        # would queue them again. The claim stops that in both regions.
        claim_key = f"mcp-analytics-usage-report:{period.start.date().isoformat()}:{org_id}"
        if not cache.add(claim_key, "1", timeout=DISPATCH_CLAIM_TIMEOUT_SECONDS):
            continue
        report["triggered_by"] = triggered_by
        try:
            capture_mcp_analytics_report.delay(organization_id=org_id, report_dict=report, at_date=report_timestamp)
            total_orgs_sent += 1
        except Exception as err:
            cache.delete(claim_key)
            failed_org_ids.append(org_id)
            logger.exception(
                "[MCP Usage Error] Failed to queue MCP analytics report for organization",
                organization_id=org_id,
                event_source="mcp_analytics_usage_report",
            )
            capture_exception(err)

    logger.info(
        f"Queued {total_orgs_sent}/{len(org_reports)} MCP analytics usage reports",
        region=get_instance_region(),
    )
    if failed_org_ids:
        # autoretry_for reruns the task, and the claims limit the rerun to these organizations.
        raise RuntimeError(f"Failed to queue MCP analytics usage reports for {len(failed_org_ids)} organizations")
