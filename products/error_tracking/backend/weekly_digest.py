import time
import datetime
from typing import Any

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS
from django.utils import timezone

import structlog

from posthog.schema import HogQLFilters

from posthog.clickhouse.query_tagging import tag_queries
from posthog.dataclasses import frozen
from posthog.exceptions import ClickHouseAtCapacity, ClickHouseClusterMemoryLimitExceeded
from posthog.ingress.dispatch.database import bounded_statement_timeout
from posthog.models import Team
from posthog.schema_enums import ProductKey

from products.error_tracking.backend.facade.contracts import SOURCE_MAPS_DOCS_URL, CrashFreeSummary, ExceptionSummary
from products.error_tracking.backend.models import ErrorTrackingIssue

logger = structlog.get_logger(__name__)

# Above HogQL's 60s default: digest scans on high-volume teams (14-day windows, plus a persons
# join when test-account filters include person properties) legitimately run past 60s. Matches
# the error_tracking ClickHouse profile's execution ceiling — keep the two in sync.
DIGEST_MAX_EXECUTION_TIME_SECONDS = 120
DIGEST_ISSUE_CANDIDATE_LIMIT = 1000


class WeeklyDigestIssueStateError(Exception):
    pass


@frozen
class _DigestIssueRanking:
    top_rows: list | None
    new_rows: list | None
    deadline: float


def get_org_ids_with_exceptions() -> list[str]:
    """Return distinct organization IDs that have teams with exceptions in the last 7 days"""
    teams_with_exceptions = get_exception_counts()
    team_id_set = {row[0] for row in teams_with_exceptions}
    if not team_id_set:
        return []

    org_ids = list(Team.objects.filter(id__in=team_id_set).values_list("organization_id", flat=True).distinct())
    return org_ids


def query_daily_rows(team: Team, filter_test_accounts: bool = True) -> list:
    """Per-day counts over 14 days. Explicit LIMIT: HogQL appends LIMIT 100 to unlimited selects.

    Missing ``$exception_issue_id`` = ingestion failure. Query errors propagate so the task retries
    instead of mistaking a failure for "no activity".
    """
    from posthog.hogql.constants import HogQLGlobalSettings
    from posthog.hogql.query import execute_hogql_query

    from posthog.clickhouse.client.connection import ClickHouseUser
    from posthog.clickhouse.workload import Workload

    tag_queries(product=ProductKey.ERROR_TRACKING, team_id=team.pk, name="weekly_digest:daily_rows")

    response = execute_hogql_query(
        query="""
            SELECT
                toDate(timestamp) AS day,
                count() AS day_count,
                countIf(isNull(properties.$exception_issue_id)) AS failure_count
            FROM events
            WHERE event = '$exception'
            AND timestamp >= toStartOfDay(now()) - INTERVAL 14 DAY
            AND timestamp < toStartOfDay(now())
            AND {filters}
            GROUP BY day
            ORDER BY day ASC
            LIMIT 14
        """,
        team=team,
        filters=HogQLFilters(filterTestAccounts=filter_test_accounts),
        # Weekly batch job: Celery pinned this to the offline cluster process-wide, Temporal does not.
        workload=Workload.OFFLINE,
        ch_user=ClickHouseUser.ERROR_TRACKING,
        settings=HogQLGlobalSettings(max_execution_time=DIGEST_MAX_EXECUTION_TIME_SECONDS),
    )
    return response.results or []


def get_exception_summary_for_team(team: Team, daily_rows: list | None = None) -> ExceptionSummary | None:
    """Exception counts, ingestion failures, and previous-week count. This week = 1-7 days ago, previous = 8-14."""
    if daily_rows is None:
        daily_rows = query_daily_rows(team)
    if not daily_rows:
        return None

    # ClickHouse returns team-timezone dates, so bucket against the team-local today, not UTC
    today = timezone.now().astimezone(team.timezone_info).date()
    exception_count = 0
    ingestion_failure_count = 0
    prev_exception_count = 0
    for day, day_count, failure_count in daily_rows:
        days_ago = (today - day).days
        if 1 <= days_ago <= 7:
            exception_count += day_count
            ingestion_failure_count += failure_count
        elif 8 <= days_ago <= 14:
            prev_exception_count += day_count

    return ExceptionSummary(
        exception_count=exception_count,
        ingestion_failure_count=ingestion_failure_count,
        prev_exception_count=prev_exception_count,
    )


ELIGIBLE_ROLES_FOR_AUTO_DIGEST = {"engineering", "data", "founder"}

# Per-project opt-in map inside User.partial_notification_settings. Mirrors the entry for this
# notification type in posthog.tasks.email._DIGEST_PROJECT_SETTING_KEYS, which is module-private.
DIGEST_PROJECT_SETTING_KEY = "error_tracking_weekly_digest_project_enabled"


def auto_select_project_for_user(
    user: Any, org_id: int, team_exception_counts: dict[int, ExceptionSummary], persist: bool = True
) -> bool:
    """For first-time users who have no ET digest project settings, auto-select the project with the most exceptions
    and persist the selection to their notification settings.

    Only auto-enrolls users with engineering, data, or founder roles. Users with other roles
    (marketing, sales, leadership, product, other, None) are marked as "processed" with an empty
    project map so auto-selection doesn't run again - they can still opt in manually via settings.

    ``persist=False`` keeps the decision in memory so a dry run routes recipients the same way
    without enrolling anyone. Returns True only when settings were written to the database.
    """
    from posthog.models.user import User
    from posthog.tasks.email_utils import auto_select_digest_project

    setting_key = DIGEST_PROJECT_SETTING_KEY
    current_settings = user.partial_notification_settings or {}
    if setting_key in current_settings:
        return False

    if not team_exception_counts:
        return False

    role = (user.role_at_organization or "").lower()
    if role not in ELIGIBLE_ROLES_FOR_AUTO_DIGEST:
        current_settings[setting_key] = {}
        if not persist:
            user.partial_notification_settings = current_settings
            return False
        User.objects.filter(pk=user.pk).update(partial_notification_settings=current_settings)
        return True

    return auto_select_digest_project(
        user=user,
        team_data=team_exception_counts,
        setting_key=setting_key,
        sort_key=lambda d: d.exception_count,
        persist=persist,
    )


def get_exception_counts(team_ids: list[int] | None = None) -> list:
    """Per-team exception counts over the last 7 days: ``(team_id, count)`` rows.

    Used both for digest routing (which teams have any exceptions) and to pick a first-time user's
    busiest project without needing a per-team build.
    """
    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.client.connection import ClickHouseUser
    from posthog.clickhouse.workload import Workload

    tag_queries(product=ProductKey.ERROR_TRACKING, name="weekly_digest:exception_counts")

    team_filter = ""
    query_params: dict = {}
    if team_ids is not None:
        team_filter = "AND team_id IN %(team_ids)s"
        query_params["team_ids"] = team_ids

    # nosemgrep: clickhouse-fstring-param-audit (team_filter is built from trusted code, not user input)
    query = f"""
    SELECT team_id, count() AS exception_count
    FROM events
    WHERE event = '$exception'
    AND timestamp >= toStartOfDay(now()) - INTERVAL 7 DAY
    AND timestamp < toStartOfDay(now())
    {team_filter}
    GROUP BY team_id
    """

    # Cross-team scan for a weekly batch job — keep it off the online cluster.
    results = sync_execute(
        query,
        query_params,
        workload=Workload.OFFLINE,
        ch_user=ClickHouseUser.ERROR_TRACKING,
        settings={"max_execution_time": DIGEST_MAX_EXECUTION_TIME_SECONDS},
    )
    return results if isinstance(results, list) else []


def get_crash_free_sessions(team: Team, filter_test_accounts: bool = True) -> CrashFreeSummary | None:
    """Calculate crash free sessions rate for the last 7 days with previous week comparison."""
    from posthog.hogql.constants import HogQLGlobalSettings
    from posthog.hogql.query import execute_hogql_query

    from posthog.clickhouse.client.connection import ClickHouseUser
    from posthog.clickhouse.workload import Workload

    # posthog.tasks.__init__ eagerly imports every task module (celery autoimport);
    # import the helper at call time so this module doesn't pull the task graph.
    from posthog.tasks.email_utils import compute_week_over_week_change  # noqa: PLC0415

    tag_queries(product=ProductKey.ERROR_TRACKING, team_id=team.pk, name="weekly_digest:crash_free_sessions")

    # A ClickHouse failure propagates (task fails and retries) rather than being swallowed into an
    # empty result. A successful query with no sessions still returns None below.
    response = execute_hogql_query(
        query="""
            SELECT
                uniqIf($session_id, timestamp >= toStartOfDay(now()) - INTERVAL 7 DAY) as total_sessions,
                uniqIf($session_id, event = '$exception' AND timestamp >= toStartOfDay(now()) - INTERVAL 7 DAY) as crash_sessions,
                uniqIf($session_id, timestamp < toStartOfDay(now()) - INTERVAL 7 DAY) as prev_total_sessions,
                uniqIf($session_id, event = '$exception' AND timestamp < toStartOfDay(now()) - INTERVAL 7 DAY) as prev_crash_sessions
            FROM events
            WHERE timestamp >= toStartOfDay(now()) - INTERVAL 14 DAY
            AND timestamp < toStartOfDay(now())
            AND notEmpty($session_id)
            AND {filters}
        """,
        team=team,
        filters=HogQLFilters(filterTestAccounts=filter_test_accounts),
        # Unfiltered 14-day session scan — the heaviest query here. Must stay off the online cluster.
        workload=Workload.OFFLINE,
        ch_user=ClickHouseUser.ERROR_TRACKING,
        settings=HogQLGlobalSettings(max_execution_time=DIGEST_MAX_EXECUTION_TIME_SECONDS),
    )

    if not response.results or not response.results[0]:
        return None

    total_sessions, crash_sessions, prev_total_sessions, prev_crash_sessions = response.results[0]
    if total_sessions == 0:
        return None

    crash_free_rate = round((1 - crash_sessions / total_sessions) * 100, 2)
    prev_crash_free_rate = (
        round((1 - prev_crash_sessions / prev_total_sessions) * 100, 2) if prev_total_sessions > 0 else None
    )

    return CrashFreeSummary(
        total_sessions=total_sessions,
        crash_free_rate=crash_free_rate,
        crash_free_rate_change=(
            compute_week_over_week_change(crash_free_rate, prev_crash_free_rate, higher_is_better=True)
            if prev_crash_free_rate is not None
            else None
        ),
        total_sessions_change=compute_week_over_week_change(total_sessions, prev_total_sessions, higher_is_better=True),
    )


def get_daily_exception_counts(team: Team, daily_rows: list | None = None) -> list[dict]:
    """Exception counts per day for the last 7 days, as sparkline-ready bars."""
    if daily_rows is None:
        daily_rows = query_daily_rows(team)

    # ClickHouse returns team-timezone dates, so bucket against the team-local today, not UTC
    today = timezone.now().astimezone(team.timezone_info).date()
    counts_by_day: dict[datetime.date, int] = {}
    for day, day_count, _failure_count in daily_rows:
        if 1 <= (today - day).days <= 7:
            counts_by_day[day] = day_count

    daily_counts: list[dict[str, Any]] = []
    for i in range(7, 0, -1):
        day = today - datetime.timedelta(days=i)
        count = counts_by_day.get(day, 0)
        daily_counts.append({"day": day.strftime("%a"), "count": count})

    max_count = max((d["count"] for d in daily_counts), default=0)
    for d in daily_counts:
        d["height_percent"] = int((d["count"] / max_count) * 100) if max_count > 0 else 0
        if d["count"] > 0 and d["height_percent"] < 5:
            d["height_percent"] = 5

    return daily_counts


def _remaining_issue_query_seconds(deadline: float) -> int:
    remaining = int(deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError("Weekly digest issue query deadline exceeded")
    return remaining


def _completed_issue_rows(rows: list, active_ids: set[str], group: int) -> list | None:
    group_rows = [row for row in rows if row[3] == group]
    active_rows = [row for row in group_rows if str(row[0]) in active_ids][:5]
    if len(active_rows) == 5 or len(group_rows) <= DIGEST_ISSUE_CANDIDATE_LIMIT:
        return active_rows
    return None


def _complete_top_issue_rows(rows: list, active_ids: set[str]) -> list | None:
    ranked = sorted((row for row in rows if str(row[0]) in active_ids), key=lambda row: row[1], reverse=True)[:5]
    for group in (0, 1):
        if _completed_issue_rows(rows, active_ids, group) is not None:
            continue
        cutoff = min(row[1] for row in rows if row[3] == group)
        if len(ranked) < 5 or ranked[-1][1] <= cutoff:
            return None
    return ranked


def _query_issue_rows(team: Team, filter_test_accounts: bool = True, *, new_only: bool = False) -> _DigestIssueRanking:
    """Rank one bounded candidate set with filtered events and current Postgres status."""
    from posthog.hogql import ast
    from posthog.hogql.constants import HogQLGlobalSettings
    from posthog.hogql.query import execute_hogql_query

    from posthog.clickhouse.client.connection import ClickHouseUser
    from posthog.clickhouse.workload import Workload

    tag_queries(product=ProductKey.ERROR_TRACKING, team_id=team.pk, name="weekly_digest:issue_rows")
    deadline = time.monotonic() + DIGEST_MAX_EXECUTION_TIME_SECONDS
    try:
        remaining = _remaining_issue_query_seconds(deadline)
        response = execute_hogql_query(
            query="""
                    SELECT
                        issue_id,
                        sum(day_count) AS occurrence_count,
                        arrayMap(x -> tupleElement(x, 2), arraySort(x -> tupleElement(x, 1), groupArray(tuple(day, day_count)))) AS daily_counts,
                        if(min(first_seen) >= toStartOfDay(now()) - INTERVAL 7 DAY, 1, 0) AS is_new
                    FROM (
                        SELECT
                            issue_id,
                            toDate(timestamp) AS day,
                            count() AS day_count,
                            min(issue_first_seen) AS first_seen
                        FROM events
                        WHERE event = '$exception'
                        AND timestamp >= toStartOfDay(now()) - INTERVAL 7 DAY
                        AND timestamp < toStartOfDay(now())
                        AND isNotNull(issue_id)
                        AND {filters}
                        GROUP BY issue_id, day
                    )
                    GROUP BY issue_id
                    HAVING NOT {new_only} OR is_new = 1
                    ORDER BY occurrence_count DESC, issue_id DESC
                    LIMIT {candidate_limit} BY is_new
                    LIMIT {max_rows}
                """,
            team=team,
            placeholders={
                "candidate_limit": ast.Constant(value=DIGEST_ISSUE_CANDIDATE_LIMIT + 1),
                "max_rows": ast.Constant(value=(1 if new_only else 2) * (DIGEST_ISSUE_CANDIDATE_LIMIT + 1)),
                "new_only": ast.Constant(value=new_only),
            },
            filters=HogQLFilters(filterTestAccounts=filter_test_accounts),
            workload=Workload.OFFLINE,
            ch_user=ClickHouseUser.ERROR_TRACKING,
            settings=HogQLGlobalSettings(max_execution_time=remaining),
            send_receive_timeout=remaining,
            execution_deadline=deadline,
        )
        rows = response.results or []
        with bounded_statement_timeout(_remaining_issue_query_seconds(deadline) * 1000, aliases=[DEFAULT_DB_ALIAS]):
            active_ids = {
                str(issue_id)
                for issue_id in ErrorTrackingIssue.objects.using(DEFAULT_DB_ALIAS)
                .filter(team=team, id__in=[row[0] for row in rows], status=ErrorTrackingIssue.Status.ACTIVE)
                .values_list("id", flat=True)
            }
        _remaining_issue_query_seconds(deadline)
    except (ClickHouseAtCapacity, ClickHouseClusterMemoryLimitExceeded):
        raise
    except Exception as error:
        raise WeeklyDigestIssueStateError("Weekly digest issue query failed") from error

    new_rows = _completed_issue_rows(rows, active_ids, 1)
    top_rows = _complete_top_issue_rows(rows, active_ids)
    return _DigestIssueRanking(
        top_rows=top_rows if not new_only else None,
        new_rows=new_rows,
        deadline=deadline,
    )


def _issues_payload(issue_rows: list, team: Team, deadline: float) -> list[dict]:
    """Top 5 of the given ranked rows, hydrated with issue names from Postgres."""
    ranked = sorted(issue_rows, key=lambda row: row[1], reverse=True)
    if not ranked:
        return []

    ranked = [(issue_id, occurrence_count, daily_counts) for issue_id, occurrence_count, daily_counts, _ in ranked]
    issue_ids = [row[0] for row in ranked]
    with bounded_statement_timeout(_remaining_issue_query_seconds(deadline) * 1000, aliases=[DEFAULT_DB_ALIAS]):
        issues_by_id = {
            str(issue.id): issue
            for issue in ErrorTrackingIssue.objects.using(DEFAULT_DB_ALIAS).filter(
                team=team, id__in=issue_ids, status=ErrorTrackingIssue.Status.ACTIVE
            )
        }
        ranked = [row for row in ranked if str(row[0]) in issues_by_id][:5]
        issues = _build_issues_list(ranked, issues_by_id, team)
    _remaining_issue_query_seconds(deadline)
    return issues


def get_top_issues_for_team(team: Team, issue_rows: _DigestIssueRanking | None = None) -> list[dict]:
    """Top 5 issues by occurrence count for the last 7 days with sparkline data."""
    if issue_rows is None:
        issue_rows = _query_issue_rows(team)
    if issue_rows.top_rows is None:
        raise WeeklyDigestIssueStateError("Weekly digest top issue candidate limit exceeded")
    return _issues_payload(issue_rows.top_rows, team, issue_rows.deadline)


def get_new_issues_for_team(team: Team, issue_rows: _DigestIssueRanking | None = None) -> list[dict]:
    """Top 5 issues first seen in the last 7 days ranked by occurrence count with sparkline data."""
    if issue_rows is None:
        issue_rows = _query_issue_rows(team, new_only=True)
    if issue_rows.new_rows is None:
        raise WeeklyDigestIssueStateError("Weekly digest new issue candidate limit exceeded")
    return _issues_payload(issue_rows.new_rows, team, issue_rows.deadline)


def _build_issues_list(results: list, issues_by_id: dict, team: Team) -> list[dict]:
    """Build issue dicts with sparkline from query results containing issue_id, occurrence_count, daily_counts."""
    from products.error_tracking.backend.logic import build_issue_permalink_path, list_first_fingerprints

    issue_ids = [issue_id for issue_id, _, _ in results if issue_id]
    first_fingerprint_by_issue_id = {
        str(fingerprint.issue_id): fingerprint.fingerprint
        for fingerprint in list_first_fingerprints(team_id=team.pk, issue_ids=issue_ids, using=DEFAULT_DB_ALIAS)
    }

    issues = []
    for issue_id, occurrence_count, daily_counts in results:
        if not issue_id:
            continue
        issue = issues_by_id.get(str(issue_id))
        sparkline = _daily_counts_to_sparkline(daily_counts)
        permalink_path = build_issue_permalink_path(
            project_id=team.pk, issue_id=issue_id, fingerprint=first_fingerprint_by_issue_id.get(str(issue_id))
        )
        issues.append(
            {
                "id": issue_id,
                "name": issue.name if issue else "Unknown issue",
                "description": issue.description if issue else None,
                "occurrence_count": occurrence_count,
                "sparkline": sparkline,
                "url": f"{settings.SITE_URL}{permalink_path}?utm_source=error_tracking_weekly_digest",
            }
        )
    return issues


def _daily_counts_to_sparkline(daily_counts: list[int]) -> list[dict]:
    """Convert a list of daily counts into sparkline bar dicts with height percentages."""
    if not daily_counts:
        return []
    max_val = max(daily_counts)
    return [{"height_percent": int((v / max_val) * 100) if max_val > 0 else 0} for v in daily_counts]


def _source_maps_wizard_command() -> str:
    """Source maps upload wizard command, mirroring sourceMapsFixWizardLogic on the frontend."""
    return "npx -y @posthog/wizard@latest upload-source-maps"


def get_source_maps_recommendation_for_team(team: Team) -> dict | None:
    """Return wizard prompt data when the team has an active 'missing source maps' recommendation.

    Mirrors the in-app banner: only surface it once the recommendation has been computed, while
    there's still a problem (not completed), and the user hasn't dismissed it. Returns ``None``
    otherwise so the digest can omit the section entirely.
    """
    from products.error_tracking.backend.logic.recommendations import RECOMMENDATIONS_BY_TYPE
    from products.error_tracking.backend.models import ErrorTrackingRecommendation

    rec = RECOMMENDATIONS_BY_TYPE.get("source_maps")
    if rec is None:
        return None

    recommendation = ErrorTrackingRecommendation.objects.filter(
        team=team, type="source_maps", dismissed_at__isnull=True
    ).first()
    if recommendation is None or recommendation.computed_at is None:
        return None

    meta = recommendation.meta or {}
    if rec.is_completed(meta):
        return None

    return {
        "unresolved_percent": round((meta.get("unresolved_pct") or 0.0) * 100),
        "lookback_hours": meta.get("lookback_hours"),
        "wizard_command": _source_maps_wizard_command(),
        "docs_url": f"{SOURCE_MAPS_DOCS_URL}?utm_source=error_tracking_weekly_digest",
    }


def _available_issue_payload(team: Team, rows: list | None, deadline: float) -> list[dict] | None:
    if rows is None:
        return None
    try:
        return _issues_payload(rows, team, deadline)
    except (ClickHouseAtCapacity, ClickHouseClusterMemoryLimitExceeded):
        raise
    except Exception as error:
        logger.warning("et_weekly_digest.issue_details_unavailable", team_id=team.pk, error_type=type(error).__name__)
        return None


def _available_issue_ranking(team: Team, filter_test_accounts: bool) -> _DigestIssueRanking | None:
    try:
        return _query_issue_rows(team, filter_test_accounts)
    except (ClickHouseAtCapacity, ClickHouseClusterMemoryLimitExceeded):
        raise
    except Exception as error:
        logger.warning("et_weekly_digest.issue_query_unavailable", team_id=team.pk, error_type=type(error).__name__)
        return None


def build_team_digest_data(
    team: Team, daily_rows: list | None = None, filter_test_accounts: bool = True
) -> dict[str, Any] | None:
    """Assemble all digest data for one team, or None when it had no exceptions this week.

    ``daily_rows`` lets a caller that already queried the team's 14-day rows hand them in
    instead of paying for the same query twice.

    ``filter_test_accounts=False`` builds from unfiltered queries, for teams whose test account
    filters make every filtered query fail. The result carries ``test_account_filters_skipped``
    so the email template can disclose that the filters were not applied.
    """
    # posthog.tasks.__init__ eagerly imports every task module (celery autoimport);
    # import the helper at call time so this module doesn't pull the task graph.
    from posthog.tasks.email_utils import compute_week_over_week_change  # noqa: PLC0415

    if daily_rows is None:
        daily_rows = query_daily_rows(team, filter_test_accounts)
    counts = get_exception_summary_for_team(team, daily_rows)
    if counts is None or counts.exception_count == 0:
        return None

    issue_rows = _available_issue_ranking(team, filter_test_accounts)
    top_issues = _available_issue_payload(team, issue_rows.top_rows, issue_rows.deadline) if issue_rows else None
    new_issues = _available_issue_payload(team, issue_rows.new_rows, issue_rows.deadline) if issue_rows else None
    issue_lists_unavailable = top_issues is None or new_issues is None

    return {
        "team": team,
        "exception_count": counts.exception_count,
        "exception_change": compute_week_over_week_change(
            counts.exception_count, counts.prev_exception_count, higher_is_better=False
        ),
        "ingestion_failure_count": counts.ingestion_failure_count,
        "issue_lists_unavailable": issue_lists_unavailable,
        "top_issues": top_issues or [],
        "new_issues": new_issues or [],
        "daily_counts": get_daily_exception_counts(team, daily_rows),
        "crash_free": get_crash_free_sessions(team, filter_test_accounts),
        "source_maps_recommendation": get_source_maps_recommendation_for_team(team),
        "test_account_filters_skipped": not filter_test_accounts,
        "error_tracking_url": f"{settings.SITE_URL}/project/{team.pk}/error-tracking?utm_source=error_tracking_weekly_digest",
        "ingestion_failures_url": build_ingestion_failures_url(team.pk),
    }


def build_ingestion_failures_url(team_id: int) -> str:
    return (
        f"{settings.SITE_URL}/project/{team_id}/activity/events#q="
        "%7B%22kind%22%3A%22DataTableNode%22%2C%22full%22%3Atrue%2C%22source%22%3A%7B%22kind%22%3A%22EventsQuery%22%2C"
        "%22select%22%3A%5B%22*%22%2C%22event%22%2C%22person_display_name%20--%20Person%22%2C"
        "%22coalesce(properties.%24current_url%2C%20properties.%24screen_name)%20--%20Url%20%2F%20Screen%22%2C"
        "%22timestamp%22%2C%22properties.events_count%22%2C%22properties.analytics_version%22%5D%2C"
        "%22after%22%3A%22-7d%22%2C%22orderBy%22%3A%5B%22timestamp%20DESC%22%5D%2C"
        "%22event%22%3A%22%24exception%22%2C%22properties%22%3A%5B%7B%22key%22%3A%22%24cymbal_errors%22%2C"
        "%22value%22%3A%22is_set%22%2C%22operator%22%3A%22is_set%22%2C%22type%22%3A%22event%22%7D%5D%7D%2C"
        "%22propertiesViaUrl%22%3Atrue%2C%22showSavedQueries%22%3Atrue%2C"
        "%22showPersistentColumnConfigurator%22%3Atrue%7D"
    )
