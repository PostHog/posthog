"""The transactional email log: every send of a project, read from the email_status_events table.

A send writes one row per status change. The queued row carries the recipient and the workflow, the sent row the
sending domain, and opens and clicks add rows of their own. A scheduled send writes a scheduled row in place of the
queued one, and the log reads it as a queued row. The delivery status of a send is its highest-ranked delivery row, so
an open never hides a bounce.
"""

from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.constants import MAX_SELECT_RETURNED_ROWS, HogQLGlobalSettings
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.client.execute import default_settings, sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User
from posthog.models.event.new_events_schema import events_route_scope
from posthog.settings import CLICKHOUSE_PER_TEAM_QUERY_SETTINGS

from products.messaging.backend.facade.contracts import (
    EmailDeliveryStatus,
    EmailLogEventKind,
    EmailStatsGroupBy,
    EmailStatsInterval,
    TransactionalEmailConversions,
    TransactionalEmailImpact,
    TransactionalEmailImpactSession,
    TransactionalEmailImpactSessions,
    TransactionalEmailLogDetail,
    TransactionalEmailLogEntry,
    TransactionalEmailLogEvent,
    TransactionalEmailResults,
    TransactionalEmailStatsBucket,
    TransactionalEmailStatsCounts,
    TransactionalEmailStatsOverTime,
    TransactionalEmailStatsRow,
    TransactionalEmailTracking,
)
from products.messaging.backend.models.email_status_sql import (
    EMAIL_CLICKS_UNTRACKED_REASON,
    EMAIL_ENGAGEMENT_STATUSES,
    EMAIL_STATUS_EVENTS_TABLE,
    EMAIL_STATUS_RETENTION_DAYS,
    EMAIL_STATUS_SHOWN_REASON,
    EMAIL_UNTRACKED_REASON,
)
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.transactional_email_key import TransactionalEmailKey
from products.messaging.backend.services.code_emails import code_emails_by_workflow
from products.messaging.backend.services.transactional_email_status import message_created_at, messages_created_at
from products.workflows.backend.facade.api import is_email_workflow_run_link_tag_enabled
from products.workflows.backend.facade.contracts import WorkflowViewAccess
from products.workflows.backend.facade.message_assets import (
    fetch_first_email_sends,
    fetch_message_assets_for_invocations,
)

RETENTION = timedelta(days=EMAIL_STATUS_RETENTION_DAYS)
# The send API stamps a message id with its own clock, which can run ahead of this one.
_CLOCK_SKEW = timedelta(minutes=5)
# A conversion window longer than this would reach past what the log keeps.
MAX_CONVERSION_WINDOW_DAYS = 30
# The results read at most this many recipients, newest sends first.
MAX_RESULTS_RECIPIENTS = 10_000
_SINCE_MS_LITERAL_BYTES = len("1700000000000, ")
_SEND_WINDOW_BYTES = len(
    "(message_id = '00000000-0000-0000-0000-000000000000' AND created_at >= '2026-01-01 00:00:00.000000'"
    " AND created_at < '2026-01-01 00:00:00.000000') OR "
)
IMPACT_WINDOW_DAYS = 7
MAX_IMPACT_SESSIONS = 200

# A message's rows sit together in the table's sort key, so grouping can finish each message as it reads on.
_GROUP_AS_READ: dict[str, int] = {"optimize_aggregation_in_order": 1}
# Reading newest first is slow when few rows match, so a search reads in any order and sorts what it finds.
_SEARCH: dict[str, int] = {"optimize_read_in_order": 0}

_ENGAGEMENT = "(" + ", ".join(f"'{status}'" for status in EMAIL_ENGAGEMENT_STATUSES) + ")"
_FIRST_ROW = "status IN ('queued', 'scheduled')"
# A scheduled send that hasn't gone out yet is waiting to go out, the same as a queued one, since its first row. A
# reschedule writes another scheduled row but doesn't queue the send again.
_STATUS = "if(status = 'scheduled', 'queued', status)"

# One row per message. `argMaxIf` keeps the delivery status, and the `anyIf` columns read the one row that sets each.
_MESSAGE_COLUMNS = f"""
    message_id,
    min(created_at) AS queued_at,
    argMaxIf({_STATUS}, version, status NOT IN {_ENGAGEMENT}) AS delivery_status,
    if(
        delivery_status = 'queued',
        minIf(status_at, {_FIRST_ROW}),
        argMaxIf(status_at, version, status NOT IN {_ENGAGEMENT})
    ) AS delivery_status_at,
    argMaxIf({EMAIL_STATUS_SHOWN_REASON}, version, status NOT IN {_ENGAGEMENT}) AS delivery_reason,
    anyIf(recipient, recipient != '') AS message_recipient,
    anyIf(function_id, function_id != '') AS message_function_id,
    anyIf(sending_domain, sending_domain != '') AS message_sending_domain,
    countIf(status = 'opened') > 0 AS was_opened,
    countIf(status = 'clicked') > 0 AS was_clicked
""".strip()
_TRACKING_REASONS = {
    "untracked_reason": EMAIL_UNTRACKED_REASON,
    "clicks_untracked_reason": EMAIL_CLICKS_UNTRACKED_REASON,
}
_OPENS_OFF = "status = 'sent' AND reason = %(untracked_reason)s"
_CLICKS_OFF = "status = 'sent' AND reason IN (%(untracked_reason)s, %(clicks_untracked_reason)s)"


@frozen
class _Period:
    start: datetime
    end: datetime


def _window(date_from: datetime | None, date_to: datetime | None) -> _Period:
    now = datetime.now(UTC)
    start = max(date_from or now - timedelta(days=7), now - RETENTION)
    # The send API stamps a message with its own clock, so "now" reaches a little ahead. A given end stays exact.
    end = min(date_to, now + _CLOCK_SKEW) if date_to else now + _CLOCK_SKEW
    return _Period(start=start, end=end)


def _message_created_at(team_id: int, message_id: UUID) -> datetime | None:
    # The log reads email_status_events, which its own consumer fills, so a send the email_status consumer has not
    # reached yet is still found.
    return message_created_at(team_id, message_id, Workload.ONLINE, lag_fallback_table=EMAIL_STATUS_EVENTS_TABLE)


@events_route_scope(HogQLQueryModifiers(useNewEventsSchema=False))
def _execute(
    team_id: int, query: str, params: dict[str, Any], settings: dict[str, int] | None = None, *, query_type: str
) -> list[tuple]:
    tag_queries(product=Product.MESSAGING, feature=Feature.QUERY, query_type=query_type)
    # The log is read by a person looking at the page, or by an agent answering one.
    return cast(
        list,
        sync_execute(
            query, {"team_id": team_id, **params}, settings=settings, workload=Workload.ONLINE, team_id=team_id
        ),
    )


def _templates_by_workflow(team_id: int, workflow_ids: Sequence[str]) -> dict[str, MessageTemplate]:
    ids = [UUID(workflow_id) for workflow_id in set(workflow_ids) if _is_uuid(workflow_id)]
    if not ids:
        return {}
    templates = MessageTemplate.objects.filter(team_id=team_id, transactional_hog_flow_id__in=ids)
    return {str(template.transactional_hog_flow_id): template for template in templates}


def _access_condition(column: str, access: WorkflowViewAccess, params: dict[str, Any]) -> str:
    if not access.can_view_deleted:
        params["viewable_workflows"] = list(access.viewable_ids)
        return f"{column} IN %(viewable_workflows)s"
    if not access.blocked_ids:
        return f"{column} != ''"
    params["blocked_workflows"] = list(access.blocked_ids)
    return f"{column} != '' AND {column} NOT IN %(blocked_workflows)s"


def _sees_no_sends(access: WorkflowViewAccess | None) -> bool:
    return access is not None and not access.can_view_deleted and not access.viewable_ids


@frozen
class _CodeSends:
    # The `template_key` of each workflow behind a send from code, which has no template to name it.
    keys: dict[str, str]
    code_email_ids: dict[str, str]


def _code_sends(team_id: int, workflow_ids: Sequence[str]) -> _CodeSends:
    ids = [UUID(workflow_id) for workflow_id in set(workflow_ids) if _is_uuid(workflow_id)]
    if not ids:
        return _CodeSends(keys={}, code_email_ids={})
    keys = TransactionalEmailKey.objects.for_team(team_id, canonical=True).filter(hog_flow_id__in=ids)
    return _CodeSends(
        keys={str(hog_flow_id): key for hog_flow_id, key in keys.values_list("hog_flow_id", "key")},
        code_email_ids={
            workflow_id: str(email.id) for workflow_id, email in code_emails_by_workflow(team_id, ids).items()
        },
    )


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _build_entries(team_id: int, rows: list[tuple]) -> list[TransactionalEmailLogEntry]:
    templates = _templates_by_workflow(team_id, [row[6] for row in rows])
    code_sends = _code_sends(team_id, [row[6] for row in rows])
    entries = []
    for row in rows:
        (message_id, queued_at, status, status_at, reason, recipient, workflow_id, domain, opened, clicked) = row
        if status not in EmailDeliveryStatus.values:
            continue
        template = templates.get(workflow_id)
        if template and template.deleted:
            template = None
        entries.append(
            TransactionalEmailLogEntry(
                message_id=str(message_id),
                created_at=queued_at,
                status=EmailDeliveryStatus(status),
                status_at=status_at,
                reason=reason or None,
                recipient=recipient,
                workflow_id=workflow_id,
                template_id=str(template.id) if template else None,
                template_name=template.name if template else code_sends.keys.get(workflow_id, ""),
                code_email_id=None if template else code_sends.code_email_ids.get(workflow_id),
                sending_domain=domain,
                opened=bool(opened),
                clicked=bool(clicked),
            )
        )
    return entries


def list_transactional_emails(
    team_id: int,
    *,
    search: str | None = None,
    status: EmailDeliveryStatus | None = None,
    reason: str | None = None,
    workflow_id: str | None = None,
    clicked: bool | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
    access: WorkflowViewAccess | None = None,
) -> tuple[list[TransactionalEmailLogEntry], bool]:
    """A page of the project's sends, newest first, and whether more follow. `access` limits the sends to the workflows
    the reader may view, and None reads them all."""
    if _sees_no_sends(access):
        return [], False
    period = _window(date_from, date_to)
    start, end = period.start, period.end
    period_filter = "team_id = %(team_id)s AND created_at >= %(start)s AND created_at < %(end)s"
    having = ["delivery_status != ''"]
    params: dict[str, Any] = {"start": start, "end": end, "limit": limit + 1, "offset": offset}
    # Only the first row names the recipient and the workflow, so these filters pick messages from first rows.
    queued_filters: list[str] = []
    settings: dict[str, int] = {}

    search = (search or "").strip()
    message_id = UUID(search) if search and _is_uuid(search) else None
    if message_id:
        sent_around = _message_created_at(team_id, message_id)
        if sent_around is None:
            return [], False
        params["message_id"] = str(message_id)
        params["start"] = max(start, sent_around - _CLOCK_SKEW)
        params["end"] = min(end, sent_around + _CLOCK_SKEW)
    elif search:
        queued_filters.append("positionCaseInsensitive(recipient, %(search)s) > 0")
        params["search"] = search
        settings.update(_SEARCH)
    delivery = _delivery_conditions(status, reason, clicked, params)
    having.extend(delivery)
    if workflow_id:
        queued_filters.append("function_id = %(workflow_id)s")
        having.append("message_function_id = %(workflow_id)s")
        params["workflow_id"] = workflow_id
    if access is not None:
        queued_filters.append(_access_condition("function_id", access, params))
        having.append(_access_condition("message_function_id", access, params))

    queued = " AND ".join([period_filter, _FIRST_ROW, *queued_filters])
    candidates = f"SELECT DISTINCT created_at, message_id FROM {EMAIL_STATUS_EVENTS_TABLE} WHERE {queued}"
    if message_id:
        scope = "AND message_id = %(message_id)s"
    elif delivery:
        # A delivery status or a click comes from all of a message's rows, so this reads every message in the period.
        settings.update(_GROUP_AS_READ)
        scope = f"AND (created_at, message_id) IN ({candidates})" if search or workflow_id else ""
    else:
        # The page comes from first rows alone, so a long period doesn't group every message to show 50 of them.
        # Kafka can deliver a first row twice, and every reschedule writes another, so the limit counts messages.
        params["candidates"] = limit + 1 + offset
        scope = (
            f"AND (created_at, message_id) IN ({candidates} ORDER BY created_at DESC, message_id DESC"
            " LIMIT %(candidates)s)"
        )

    rows = _execute(
        team_id,
        f"""
        SELECT {_MESSAGE_COLUMNS}
        FROM {EMAIL_STATUS_EVENTS_TABLE}
        WHERE {period_filter} {scope}
        GROUP BY created_at, message_id
        HAVING {" AND ".join(having)}
        ORDER BY queued_at DESC, message_id DESC
        LIMIT %(limit)s OFFSET %(offset)s
        """,
        params,
        settings or None,
        query_type="transactional_email_log_list",
    )
    has_more = len(rows) > limit
    return _build_entries(team_id, rows[:limit]), has_more


def _delivery_conditions(
    status: EmailDeliveryStatus | None, reason: str | None, clicked: bool | None, params: dict[str, Any]
) -> list[str]:
    conditions: list[str] = []
    if status:
        conditions.append("delivery_status = %(status)s")
        params["status"] = status.value
    if reason:
        conditions.append("delivery_reason = %(reason)s")
        params["reason"] = reason
    if clicked is not None:
        conditions.append("was_clicked" if clicked else "NOT was_clicked")
    return conditions


# The events cluster has no email status tables, so a project that reads events_json still reads its sends here.
@events_route_scope(HogQLQueryModifiers(useNewEventsSchema=False))
def get_transactional_email(
    team_id: int, message_id: UUID, *, access: WorkflowViewAccess | None = None
) -> TransactionalEmailLogDetail | None:
    """One send with every status it went through, or None when the project has no send with this id, or the reader
    may not view its workflow."""
    queued = _message_created_at(team_id, message_id)
    if queued is None:
        return None
    params = {
        "message_id": str(message_id),
        "start": queued - _CLOCK_SKEW,
        "end": queued + _CLOCK_SKEW,
        **_TRACKING_REASONS,
    }
    where = "team_id = %(team_id)s AND message_id = %(message_id)s AND created_at >= %(start)s AND created_at < %(end)s"

    rows = _execute(
        team_id,
        f"SELECT {_MESSAGE_COLUMNS} FROM {EMAIL_STATUS_EVENTS_TABLE} WHERE {where} GROUP BY message_id",
        params,
        query_type="transactional_email_log_detail",
    )
    entries = _build_entries(team_id, rows)
    if not entries or (access is not None and not access.allows(entries[0].workflow_id)):
        return None
    entry = entries[0]

    events = _execute(
        team_id,
        # Kafka can deliver a status twice, and this table keeps every row. A repeat has the same status and time.
        f"""
        SELECT
            {_STATUS},
            status_at,
            {EMAIL_STATUS_SHOWN_REASON} AS shown_reason,
            max({_OPENS_OFF}) AS opens_off,
            max({_CLICKS_OFF}) AS clicks_off
        FROM {EMAIL_STATUS_EVENTS_TABLE}
        WHERE {where}
        GROUP BY status, status_at, shown_reason
        ORDER BY status_at, max(version)
        """,
        params,
        query_type="transactional_email_log_timeline",
    )
    timeline: list[TransactionalEmailLogEvent] = []
    for kind, at, reason, *_tracking in events:
        if kind not in EmailLogEventKind.values:
            continue
        # A failed email step also fails its run, and the run writes a second, vaguer failure. Show the first only.
        if kind == EmailLogEventKind.FAILED and timeline and timeline[-1].kind == EmailLogEventKind.FAILED:
            continue
        # Each reschedule writes another scheduled row, but the send was queued once.
        if kind == EmailLogEventKind.QUEUED and any(event.kind == EmailLogEventKind.QUEUED for event in timeline):
            continue
        timeline.append(TransactionalEmailLogEvent(kind=EmailLogEventKind(kind), at=at, reason=reason or None))

    assets = fetch_message_assets_for_invocations(team_id, [entry.message_id], after=queued - _CLOCK_SKEW)
    asset = assets[0] if assets else None
    template = _templates_by_workflow(team_id, [entry.workflow_id]).get(entry.workflow_id)
    return TransactionalEmailLogDetail(
        entry=entry,
        timeline=timeline,
        subject=asset.subject if asset else "",
        distinct_id=asset.distinct_id if asset else "",
        # The stored copy opens through its workflow, so a deleted workflow's copy can't be shown.
        action_id=asset.action_id if asset and (access is None or entry.workflow_id in access.viewable_ids) else "",
        # A send from code can override its code email's sensitive setting, and its stored copy follows the send, so
        # the copy itself shows whether the content was withheld.
        sensitive=bool(template and template.sensitive),
        tracking=TransactionalEmailTracking(
            opens=not any(opens_off for *_, opens_off, _ in events),
            clicks=not any(clicks_off for *_, clicks_off in events),
        ),
    )


@events_route_scope(HogQLQueryModifiers(useNewEventsSchema=False))
def transactional_emails_in_log(
    team_id: int, sends: Sequence[tuple[UUID, str]], *, access: WorkflowViewAccess
) -> set[UUID]:
    """The sends, given as message ID and workflow ID, whose page `get_transactional_email` would show the reader."""
    viewable = [message_id for message_id, workflow_id in sends if access.allows(workflow_id)]
    kept: set[UUID] = set()
    for batch in _batches_by_query_size(team_id, viewable, lambda _: _SEND_WINDOW_BYTES):
        queued = messages_created_at(team_id, batch, Workload.ONLINE, lag_fallback_table=EMAIL_STATUS_EVENTS_TABLE)
        if queued:
            kept |= _sends_in_log(team_id, queued, access)
    return kept


def _sends_in_log(team_id: int, queued: dict[UUID, datetime], access: WorkflowViewAccess) -> set[UUID]:
    params: dict[str, Any] = {}
    windows = []
    for index, (message_id, queued_at) in enumerate(queued.items()):
        params |= {
            f"message_{index}": str(message_id),
            f"start_{index}": queued_at - _CLOCK_SKEW,
            f"end_{index}": queued_at + _CLOCK_SKEW,
        }
        windows.append(
            f"(message_id = %(message_{index})s AND created_at >= %(start_{index})s AND created_at < %(end_{index})s)"
        )
    rows = _execute(
        team_id,
        f"""
        SELECT message_id, delivery_status, message_function_id
        FROM (
            SELECT {_MESSAGE_COLUMNS}
            FROM {EMAIL_STATUS_EVENTS_TABLE}
            WHERE team_id = %(team_id)s AND ({" OR ".join(windows)})
            GROUP BY message_id
        )
        """,
        params,
        query_type="transactional_email_log_membership",
    )
    return {
        UUID(str(message_id))
        for message_id, delivery_status, workflow_id in rows
        if delivery_status in EmailDeliveryStatus.values and access.allows(workflow_id)
    }


def transactional_email_stats(
    team_id: int,
    group_by: EmailStatsGroupBy,
    *,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    access: WorkflowViewAccess | None = None,
) -> list[TransactionalEmailStatsRow]:
    """How many sends reached each status, per template or per sending domain, busiest first."""
    if _sees_no_sends(access):
        return []
    period = _window(date_from, date_to)
    start, end = period.start, period.end
    params: dict[str, Any] = {"start": start, "end": end}
    access_filter = f"AND {_access_condition('message_function_id', access, params)}" if access is not None else ""
    group_column = "message_function_id" if group_by == EmailStatsGroupBy.TEMPLATE else "message_sending_domain"
    rows = _execute(
        team_id,
        f"""
        SELECT
            {group_column} AS group_key,
            countIf(delivery_status IN ('sent', 'delivered', 'bounced', 'complained')) AS sent,
            countIf(delivery_status IN ('delivered', 'complained')) AS delivered,
            countIf(delivery_status = 'bounced') AS bounced,
            countIf(delivery_status = 'complained') AS complained,
            countIf(was_opened) AS opened,
            countIf(was_clicked) AS clicked,
            countIf(delivery_status = 'failed') AS failed
        FROM (
            SELECT {_MESSAGE_COLUMNS}
            FROM {EMAIL_STATUS_EVENTS_TABLE}
            WHERE team_id = %(team_id)s AND created_at >= %(start)s AND created_at < %(end)s
            GROUP BY created_at, message_id
        )
        WHERE delivery_status != '' AND group_key != '' {access_filter}
        GROUP BY group_key
        ORDER BY sent + failed DESC, group_key
        LIMIT 200
        """,
        params,
        _GROUP_AS_READ,
        query_type="transactional_email_stats",
    )
    templates = (
        _templates_by_workflow(team_id, [row[0] for row in rows]) if group_by == EmailStatsGroupBy.TEMPLATE else {}
    )
    code_sends = (
        _code_sends(team_id, [row[0] for row in rows])
        if group_by == EmailStatsGroupBy.TEMPLATE
        else _CodeSends(keys={}, code_email_ids={})
    )
    stats = []
    for key, sent, delivered, bounced, complained, opened, clicked, failed in rows:
        template = templates.get(key)
        live_template = template if template and not template.deleted else None
        if group_by == EmailStatsGroupBy.TEMPLATE:
            label = live_template.name if live_template else code_sends.keys.get(key, "")
            code_email_id = None if live_template else code_sends.code_email_ids.get(key)
            key = str(template.id) if template else key
        else:
            label = key
            code_email_id = None
        stats.append(
            TransactionalEmailStatsRow(
                key=key,
                label=label,
                template_id=str(live_template.id) if live_template else None,
                code_email_id=code_email_id,
                sent=sent,
                delivered=delivered,
                bounced=bounced,
                complained=complained,
                opened=opened,
                clicked=clicked,
                failed=failed,
            )
        )
    return stats


_INTERVAL_BUCKET_FUNCTION = {
    EmailStatsInterval.MINUTE: "toStartOfFiveMinutes",
    EmailStatsInterval.HOUR: "toStartOfHour",
    EmailStatsInterval.DAY: "toStartOfDay",
}


def _stats_interval(span: timedelta) -> EmailStatsInterval:
    if span <= timedelta(hours=2):
        return EmailStatsInterval.MINUTE
    if span <= timedelta(days=2):
        return EmailStatsInterval.HOUR
    return EmailStatsInterval.DAY


def _bucket_starts(start: datetime, end: datetime, interval: EmailStatsInterval, tz: ZoneInfo) -> list[datetime]:
    """The UTC start of every bucket from the one holding `start` up to `end`, in local time for the bucket edges."""
    local = start.astimezone(tz).replace(second=0, microsecond=0)
    if interval == EmailStatsInterval.DAY:
        day = local.replace(hour=0, minute=0)
        starts = []
        while day.astimezone(UTC) < end:
            starts.append(day.astimezone(UTC))
            # Wall-clock addition keeps each bucket on local midnight across a daylight saving change.
            day += timedelta(days=1)
        return starts
    if interval == EmailStatsInterval.HOUR:
        local, step = local.replace(minute=0), timedelta(hours=1)
    else:
        local, step = local.replace(minute=local.minute - local.minute % 5), timedelta(minutes=5)
    # UTC addition keeps the repeated hour when the clocks go back.
    moment = local.astimezone(UTC)
    starts = []
    while moment < end:
        starts.append(moment)
        moment += step
    return starts


def _sum_counts(counts: Sequence[TransactionalEmailStatsCounts]) -> TransactionalEmailStatsCounts:
    return TransactionalEmailStatsCounts(
        sent=sum(count.sent for count in counts),
        delivered=sum(count.delivered for count in counts),
        bounced=sum(count.bounced for count in counts),
        complained=sum(count.complained for count in counts),
        failed=sum(count.failed for count in counts),
    )


def transactional_email_stats_over_time(
    team_id: int,
    timezone: str,
    *,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    access: WorkflowViewAccess | None = None,
) -> TransactionalEmailStatsOverTime:
    """Delivery counts per time bucket in the team's timezone, with every empty bucket filled in."""
    period = _window(date_from, date_to)
    now = datetime.now(UTC)
    # The window reaches past now for clock skew, which is not time that the previous period can be compared with.
    span = min(period.end, now) - period.start
    interval = _stats_interval(span)
    tz = ZoneInfo(timezone)
    previous_start = period.start - span
    has_full_previous = previous_start >= now - RETENTION

    rows: list[tuple] = []
    if not _sees_no_sends(access):
        params: dict[str, Any] = {
            "start": previous_start if has_full_previous else period.start,
            "end": period.end,
            "period_start": period.start,
            "timezone": timezone,
        }
        access_filter = f"AND {_access_condition('message_function_id', access, params)}" if access is not None else ""
        rows = _execute(
            team_id,
            f"""
            SELECT
                queued_at >= %(period_start)s AS in_period,
                {_INTERVAL_BUCKET_FUNCTION[interval]}(queued_at, %(timezone)s) AS bucket,
                countIf(delivery_status IN ('sent', 'delivered', 'bounced', 'complained')) AS sent,
                countIf(delivery_status IN ('delivered', 'complained')) AS delivered,
                countIf(delivery_status = 'bounced') AS bounced,
                countIf(delivery_status = 'complained') AS complained,
                countIf(delivery_status = 'failed') AS failed
            FROM (
                SELECT {_MESSAGE_COLUMNS}
                FROM {EMAIL_STATUS_EVENTS_TABLE}
                WHERE team_id = %(team_id)s AND created_at >= %(start)s AND created_at < %(end)s
                GROUP BY created_at, message_id
            )
            WHERE delivery_status != '' {access_filter}
            GROUP BY in_period, bucket
            """,
            params,
            _GROUP_AS_READ,
            query_type="transactional_email_stats_over_time",
        )

    current: dict[datetime, TransactionalEmailStatsCounts] = {}
    previous: list[TransactionalEmailStatsCounts] = []
    for in_period, bucket, sent, delivered, bounced, complained, failed in rows:
        counts = TransactionalEmailStatsCounts(
            sent=sent, delivered=delivered, bounced=bounced, complained=complained, failed=failed
        )
        if in_period:
            current[bucket.astimezone(UTC)] = counts
        else:
            previous.append(counts)

    empty = TransactionalEmailStatsCounts(sent=0, delivered=0, bounced=0, complained=0, failed=0)
    # A day that starts at 01:00 local time has a bucket the clock arithmetic can't name, so the rows' own keys stay.
    starts = sorted({*_bucket_starts(period.start, min(period.end, now), interval, tz), *current})
    buckets = [TransactionalEmailStatsBucket(start=start, counts=current.get(start, empty)) for start in starts]
    return TransactionalEmailStatsOverTime(
        interval=interval,
        timezone=timezone,
        buckets=buckets,
        previous=_sum_counts(previous) if has_full_previous else None,
    )


def transactional_email_results(
    team: Team,
    user: User | None,
    workflow_id: str,
    event: str,
    *,
    window_days: int = 7,
    revenue_property: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> TransactionalEmailResults:
    """Of the people a transactional email was sent to, how many did `event` within `window_days` of their first send,
    and the revenue those events carried."""
    tag_queries(product=Product.MESSAGING, feature=Feature.QUERY)
    period = _window(date_from, date_to)
    start, end = period.start, period.end
    window = timedelta(days=min(max(window_days, 1), MAX_CONVERSION_WINDOW_DAYS))
    sends = fetch_first_email_sends(team.id, workflow_id, start, end, limit=MAX_RESULTS_RECIPIENTS)
    if not sends:
        return TransactionalEmailResults(recipients=0, converted=0, revenue=0.0, median_hours_to_convert=None)

    # The same person can be reached under several distinct ids, so the send and the conversion meet on the person.
    person_by_distinct_id = _persons_for_distinct_ids(team, user, list(sends))
    first_send: dict[str, datetime] = {}
    for distinct_id, sent_at in sends.items():
        person = person_by_distinct_id.get(distinct_id, f"distinct:{distinct_id}")
        first_send[person] = min(first_send.get(person, sent_at), sent_at)

    conversions = _conversions(
        team, user, event, revenue_property, list(sends), first_send, window, start, end + window
    )
    converted_at = {person: conversion.first_at for person, conversion in conversions.items()}
    revenue = sum(conversion.revenue for conversion in conversions.values())

    hours = [(converted_at[person] - first_send[person]).total_seconds() / 3600 for person in converted_at]
    return TransactionalEmailResults(
        recipients=len(first_send),
        converted=len(converted_at),
        revenue=round(revenue, 2),
        median_hours_to_convert=round(median(hours), 2) if hours else None,
    )


def transactional_email_impact(
    team: Team,
    user: User | None,
    workflow_id: str,
    event: str | None,
    *,
    can_query_events: bool,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> TransactionalEmailImpact:
    """How far one email's sends got, from sent to clicked, how many distinct sessions had a pageview in the period or
    the week after it whose URL carries the link tag of a clicked send, and how often the person behind a send did
    `event` within a week of clicking, against sends that were delivered and never clicked."""
    period = _window(date_from, date_to)
    params: dict[str, Any] = {
        "start": period.start,
        "end": period.end,
        "workflow_id": workflow_id,
        **_TRACKING_REASONS,
    }
    [(sent, delivered, opened, clicked, not_clicked, untracked, clicks_untracked)] = _execute(
        team.id,
        f"""
        SELECT
            countIf(delivery_status IN ('sent', 'delivered', 'bounced', 'complained')),
            countIf(delivery_status IN ('delivered', 'complained')),
            countIf(was_opened),
            countIf(was_clicked),
            countIf(delivery_status IN ('delivered', 'complained') AND NOT was_clicked AND NOT clicks_off),
            countIf(delivery_status IN ('sent', 'delivered', 'bounced', 'complained') AND opens_off),
            countIf(delivery_status IN ('sent', 'delivered', 'bounced', 'complained') AND clicks_off AND NOT opens_off)
        FROM (
            SELECT
                {_MESSAGE_COLUMNS},
                countIf({_OPENS_OFF}) > 0 AS opens_off,
                countIf({_CLICKS_OFF}) > 0 AS clicks_off
            FROM {EMAIL_STATUS_EVENTS_TABLE}
            WHERE team_id = %(team_id)s AND created_at >= %(start)s AND created_at < %(end)s
            GROUP BY created_at, message_id
        )
        WHERE delivery_status != '' AND message_function_id = %(workflow_id)s
        """,
        params,
        _GROUP_AS_READ,
        query_type="transactional_email_impact_funnel",
    )
    link_tagging_enabled = is_email_workflow_run_link_tag_enabled(team_id=team.id)
    sessions = _SessionCount(sessions=None, capped_at=None)
    if link_tagging_enabled and can_query_events:
        sessions = (
            _sessions_with_a_pageview_from_the_email(team, user, workflow_id, period)
            if clicked
            else _SessionCount(sessions=0, capped_at=None)
        )
    after_click: TransactionalEmailConversions | None = None
    without_click: TransactionalEmailConversions | None = None
    if event:
        sends = _sends_to_follow(team, workflow_id, period)
        converted = _converted_sends(team, user, event, sends)
        after_click = _conversions_of([send for send in sends if send.clicked], converted)
        without_click = _conversions_of([send for send in sends if not send.clicked], converted)
    return TransactionalEmailImpact(
        sent=sent,
        delivered=delivered,
        opened=opened,
        clicked=clicked,
        not_clicked=not_clicked,
        untracked=untracked,
        clicks_untracked=clicks_untracked,
        window_days=IMPACT_WINDOW_DAYS,
        after_click=after_click,
        without_click=without_click,
        sessions=sessions.sessions,
        sessions_capped_at=sessions.capped_at,
        link_tagging_enabled=link_tagging_enabled,
    )


@frozen
class _SessionCount:
    sessions: int | None
    capped_at: int | None


def _sessions_with_a_pageview_from_the_email(
    team: Team, user: User | None, workflow_id: str, period: _Period
) -> _SessionCount:
    # The session count is optional, so a failed count leaves sessions empty and keeps the funnel and the conversions.
    try:
        return _count_sessions(team, user, workflow_id, period)
    except Exception as error:
        capture_exception(error, {"workflow_id": workflow_id, "team_id": team.id})
        return _SessionCount(sessions=None, capped_at=None)


def _count_sessions(team: Team, user: User | None, workflow_id: str, period: _Period) -> _SessionCount:
    clicked = list(_clicked_sends(team, workflow_id, period, limit=MAX_RESULTS_RECIPIENTS + 1))
    capped_at = MAX_RESULTS_RECIPIENTS if len(clicked) > MAX_RESULTS_RECIPIENTS else None
    sessions: set[str] = set()
    for batch in _batches_by_query_size(team.id, clicked[:MAX_RESULTS_RECIPIENTS], _escaped_literal_bytes):
        batch_sessions = _sessions_in_batch(team, user, batch, period)
        # A batch that fills the row limit can hold more sessions than it returned, so the count is unknown.
        if len(batch_sessions) >= MAX_SELECT_RETURNED_ROWS:
            return _SessionCount(sessions=None, capped_at=None)
        sessions |= batch_sessions
    return _SessionCount(sessions=len(sessions), capped_at=capped_at)


def _clicked_sends(
    team: Team, workflow_id: str | None, period: _Period, *, limit: int, access: WorkflowViewAccess | None = None
) -> dict[str, str]:
    """The newest clicked sends, keyed by message id, with the workflow behind each. Without a workflow they come
    from every workflow `access` lets the reader view."""
    params: dict[str, Any] = {"start": period.start, "end": period.end, "limit": limit}
    if workflow_id is not None:
        params["workflow_id"] = workflow_id
        workflow_condition = "message_function_id = %(workflow_id)s"
    elif access is not None:
        workflow_condition = _access_condition("message_function_id", access, params)
    else:
        workflow_condition = "message_function_id != ''"
    rows = _execute(
        team.id,
        f"""
        SELECT toString(message_id), message_function_id
        FROM (
            SELECT {_MESSAGE_COLUMNS}
            FROM {EMAIL_STATUS_EVENTS_TABLE}
            WHERE team_id = %(team_id)s AND created_at >= %(start)s AND created_at < %(end)s
            GROUP BY created_at, message_id
        )
        WHERE {workflow_condition} AND delivery_status != '' AND was_clicked
        ORDER BY queued_at DESC, message_id DESC
        LIMIT %(limit)s
        """,
        params,
        _GROUP_AS_READ,
        query_type="transactional_email_impact_clicked_sends",
    )
    return dict(rows)


def _sessions_in_batch(team: Team, user: User | None, message_ids: list[str], period: _Period) -> set[str]:
    # The email worker tags each link on the sender's own domain with ph_workflow_run=<invocation id>, and the
    # invocation id is the send's message id.
    response = execute_hogql_query(
        """
        SELECT DISTINCT $session_id
        FROM events
        WHERE event = '$pageview'
          AND timestamp >= {start} AND timestamp < {end}
          AND $session_id != ''
          AND position(properties.$current_url, 'ph_workflow_run=') > 0
          AND extractURLParameter(properties.$current_url, 'ph_workflow_run') IN {message_ids}
        LIMIT {limit}
        """,
        team=team,
        user=user,
        placeholders={
            "start": ast.Constant(value=period.start),
            "end": ast.Constant(value=period.end + timedelta(days=IMPACT_WINDOW_DAYS)),
            "message_ids": ast.Constant(value=message_ids),
            "limit": ast.Constant(value=MAX_SELECT_RETURNED_ROWS),
        },
        query_type="transactional_email_impact_sessions",
        workload=Workload.ONLINE,
        # A timed-out scan must fail rather than return a partial count that reads as complete.
        settings=HogQLGlobalSettings(timeout_overflow_mode="throw"),
    )
    return {session_id for (session_id,) in response.results or []}


def transactional_email_impact_sessions(
    team: Team,
    user: User | None,
    workflow_id: str | None,
    *,
    access: WorkflowViewAccess | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    landed_before: datetime | None = None,
    limit: int = MAX_IMPACT_SESSIONS,
) -> TransactionalEmailImpactSessions:
    """The newest sessions with a pageview from a clicked send of one workflow, or, without a workflow, of every
    workflow `access` lets the reader view."""
    link_tagging_enabled = is_email_workflow_run_link_tag_enabled(team_id=team.id)
    none_found = TransactionalEmailImpactSessions(
        sessions=(), has_more=False, link_tagging_enabled=link_tagging_enabled
    )
    if not link_tagging_enabled or _sees_no_sends(access):
        return none_found
    period = _window(date_from, date_to)
    if landed_before is not None and landed_before <= period.start:
        return none_found
    clicked = _clicked_sends(
        team, workflow_id, _sent_before(period, landed_before), limit=MAX_RESULTS_RECIPIENTS, access=access
    )
    batches = list(_batches_by_query_size(team.id, list(clicked), _escaped_literal_bytes))
    if not batches:
        return none_found
    newest_sends = batches[0]
    sends_left_out = len(batches) > 1 or len(clicked) >= MAX_RESULTS_RECIPIENTS
    landings = _session_landings_in_batch(team, user, newest_sends, period, landed_before, limit=limit)
    newest = sorted(landings, key=lambda landing: (landing.first_pageview_at, landing.session_id), reverse=True)
    return TransactionalEmailImpactSessions(
        sessions=tuple(
            TransactionalEmailImpactSession(
                session_id=landing.session_id,
                message_id=landing.message_id,
                workflow_id=clicked[landing.message_id],
                first_pageview_at=landing.first_pageview_at,
            )
            for landing in newest[:limit]
        ),
        has_more=len(newest) > limit or sends_left_out,
        link_tagging_enabled=link_tagging_enabled,
    )


def _sent_before(period: _Period, landed_before: datetime | None) -> _Period:
    if landed_before is None or landed_before >= period.end:
        return period
    padded = landed_before + _CLOCK_SKEW
    whole_second = padded.replace(microsecond=0)
    end = whole_second if whole_second == padded else whole_second + timedelta(seconds=1)
    return _Period(start=period.start, end=min(period.end, end))


@frozen
class _SessionLanding:
    session_id: str
    message_id: str
    first_pageview_at: datetime


def _session_landings_in_batch(
    team: Team,
    user: User | None,
    message_ids: list[str],
    period: _Period,
    landed_before: datetime | None,
    *,
    limit: int,
) -> list[_SessionLanding]:
    end = period.end + timedelta(days=IMPACT_WINDOW_DAYS)
    response = execute_hogql_query(
        """
        SELECT
            $session_id,
            argMin(run_id, tuple(timestamp, run_id)),
            min(timestamp) AS first_pageview_at
        FROM (
            SELECT $session_id, timestamp, extractURLParameter(properties.$current_url, 'ph_workflow_run') AS run_id
            FROM events
            WHERE event = '$pageview'
              AND timestamp >= {start} AND timestamp < {end}
              AND $session_id != ''
              AND position(properties.$current_url, 'ph_workflow_run=') > 0
              AND extractURLParameter(properties.$current_url, 'ph_workflow_run') IN {message_ids}
        )
        GROUP BY $session_id
        ORDER BY first_pageview_at DESC, $session_id DESC
        LIMIT {limit}
        """,
        team=team,
        user=user,
        placeholders={
            "start": ast.Constant(value=period.start),
            "end": ast.Constant(value=min(end, landed_before) if landed_before else end),
            "message_ids": ast.Constant(value=message_ids),
            "limit": ast.Constant(value=limit + 1),
        },
        query_type="transactional_email_impact_session_list",
        workload=Workload.ONLINE,
        settings=HogQLGlobalSettings(timeout_overflow_mode="throw"),
    )
    return [
        _SessionLanding(session_id=session_id, message_id=message_id, first_pageview_at=at)
        for (session_id, message_id, at) in response.results or []
    ]


@frozen
class _FollowedSend:
    message_id: str
    distinct_id: str
    clicked: bool
    since: datetime


def _sends_to_follow(team: Team, workflow_id: str, period: _Period) -> list[_FollowedSend]:
    rows = _execute(
        team.id,
        f"""
        SELECT toString(message_id), was_clicked, if(was_clicked, first_clicked_at, greatest(queued_at, first_sent_at))
        FROM (
            SELECT
                {_MESSAGE_COLUMNS},
                minIf(status_at, status = 'clicked') AS first_clicked_at,
                minIf(status_at, status = 'sent') AS first_sent_at,
                countIf({_CLICKS_OFF}) > 0 AS clicks_off
            FROM {EMAIL_STATUS_EVENTS_TABLE}
            WHERE team_id = %(team_id)s AND created_at >= %(start)s AND created_at < %(end)s
            GROUP BY created_at, message_id
        )
        WHERE message_function_id = %(workflow_id)s AND delivery_status != ''
          AND (was_clicked OR (delivery_status IN ('delivered', 'complained') AND NOT clicks_off))
        ORDER BY queued_at DESC
        LIMIT %(limit)s BY was_clicked
        """,
        {
            "start": period.start,
            "end": period.end,
            "workflow_id": workflow_id,
            "limit": MAX_RESULTS_RECIPIENTS,
            **_TRACKING_REASONS,
        },
        _GROUP_AS_READ,
        query_type="transactional_email_impact_sends",
    )
    assets = fetch_message_assets_for_invocations(team.id, [row[0] for row in rows], after=period.start - _CLOCK_SKEW)
    distinct_ids = {
        asset.invocation_id: asset.distinct_id
        for asset in assets
        if asset.function_id == workflow_id and asset.distinct_id
    }
    return [
        _FollowedSend(
            message_id=message_id,
            distinct_id=distinct_ids[message_id],
            clicked=bool(was_clicked),
            since=since.replace(tzinfo=UTC),
        )
        for message_id, was_clicked, since in rows
        if message_id in distinct_ids
    ]


def _converted_sends(team: Team, user: User | None, event: str, sends: list[_FollowedSend]) -> set[str]:
    converted: set[str] = set()
    for batch in _batches_by_query_size(team.id, sends, _query_bytes_of):
        converted |= {batch[index - 1].message_id for index in _converted_in_batch(team, user, event, batch)}
    return converted


def _max_query_size(team_id: int) -> int:
    team_limit = CLICKHOUSE_PER_TEAM_QUERY_SETTINGS.get(str(team_id), {}).get("max_query_size")
    # ClickHouse reads a zero max_query_size as no limit, so batches then follow the default limit.
    return team_limit if isinstance(team_limit, int) and team_limit > 0 else default_settings()["max_query_size"]


def _batches_by_query_size[T](team_id: int, items: list[T], query_bytes_of: Callable[[T], int]) -> Iterator[list[T]]:
    # The batched values take at most a quarter of the query, which leaves the rest for the query text around them.
    budget = _max_query_size(team_id) // 4
    batch: list[T] = []
    batch_bytes = 0
    for item in items:
        item_bytes = query_bytes_of(item)
        if batch and batch_bytes + item_bytes > budget:
            yield batch
            batch, batch_bytes = [], 0
        batch.append(item)
        batch_bytes += item_bytes
    if batch:
        yield batch


def _query_bytes_of(send: _FollowedSend) -> int:
    return _escaped_literal_bytes(send.distinct_id) + _SINCE_MS_LITERAL_BYTES


def _escaped_literal_bytes(value: str) -> int:
    return 2 * len(value.encode()) + len("'', ")


def _converted_in_batch(team: Team, user: User | None, event: str, sends: list[_FollowedSend]) -> set[int]:
    window = timedelta(days=IMPACT_WINDOW_DAYS)
    start = min(send.since for send in sends)
    end = max(send.since for send in sends) + window + timedelta(seconds=1)
    response = execute_hogql_query(
        _IMPACT_CONVERSIONS,
        team=team,
        user=user,
        placeholders={
            "event": ast.Constant(value=event),
            "start": ast.Constant(value=start),
            "end": ast.Constant(value=end),
            "revenue": ast.Constant(value=None),
            "send_distinct_ids": ast.Constant(value=[send.distinct_id for send in sends]),
            "distinct_ids": parse_select("SELECT distinct_id FROM sends"),
            "since_ms": ast.Constant(value=[int(send.since.timestamp() * 1000) for send in sends]),
            "window_seconds": ast.Constant(value=int(window.total_seconds())),
            "limit": ast.Constant(value=len(sends)),
        },
        query_type="transactional_email_impact_conversions",
        workload=Workload.ONLINE,
    )
    return {position for (position,) in response.results or []}


def _conversions_of(sends: list[_FollowedSend], converted: set[str]) -> TransactionalEmailConversions:
    return TransactionalEmailConversions(
        sends=len(sends), converted=sum(1 for send in sends if send.message_id in converted)
    )


def _persons_for_distinct_ids(team: Team, user: User | None, distinct_ids: list[str]) -> dict[str, str]:
    persons: dict[str, str] = {}
    for batch in _batches_by_query_size(team.id, distinct_ids, _escaped_literal_bytes):
        persons |= _persons_in_batch(team, user, batch)
    return persons


def _persons_in_batch(team: Team, user: User | None, distinct_ids: list[str]) -> dict[str, str]:
    response = execute_hogql_query(
        """
        SELECT distinct_id, toString(person_id) FROM person_distinct_ids
        WHERE distinct_id IN {distinct_ids}
        LIMIT {limit}
        """,
        team=team,
        user=user,
        placeholders={"distinct_ids": ast.Constant(value=distinct_ids), "limit": ast.Constant(value=len(distinct_ids))},
        query_type="transactional_email_results_persons",
        workload=Workload.ONLINE,
    )
    return dict(response.results or [])


_RECIPIENT_EVENTS = """
    SELECT
        if(person_id IN (SELECT person_id FROM person_distinct_ids WHERE distinct_id IN {distinct_ids}),
           toString(person_id), concat('distinct:', distinct_id)) AS recipient,
        timestamp,
        {revenue} AS value
    FROM events
    WHERE event = {event}
      AND timestamp >= {start} AND timestamp < {end}
      AND (distinct_id IN {distinct_ids}
           OR person_id IN (SELECT person_id FROM person_distinct_ids WHERE distinct_id IN {distinct_ids}))
"""


_IMPACT_CONVERSIONS = (
    """
    WITH
        sends AS (
            SELECT
                tupleElement(send, 1) AS position,
                tupleElement(send, 2) AS distinct_id,
                fromUnixTimestamp64Milli(tupleElement(send, 3)) AS since
            FROM (
                SELECT arrayJoin(arrayZip(arrayEnumerate(batch_distinct_ids), batch_distinct_ids, batch_since_ms)) AS send
                FROM (SELECT {send_distinct_ids} AS batch_distinct_ids, {since_ms} AS batch_since_ms)
            )
        ),
        recipients AS (
            SELECT
                sends.position AS position,
                sends.since AS since,
                if(persons.distinct_id != '', toString(persons.person_id), concat('distinct:', sends.distinct_id))
                    AS recipient
            FROM sends
            LEFT JOIN (
                SELECT distinct_id, person_id FROM person_distinct_ids
                WHERE distinct_id IN (SELECT distinct_id FROM sends)
            ) AS persons ON persons.distinct_id = sends.distinct_id
        )
    SELECT DISTINCT recipients.position
    FROM ("""
    + _RECIPIENT_EVENTS
    + """) AS conversions
    INNER JOIN recipients ON conversions.recipient = recipients.recipient
    WHERE conversions.timestamp >= recipients.since
      AND conversions.timestamp <= recipients.since + toIntervalSecond({window_seconds})
    LIMIT {limit}
    """
)


@frozen
class _Conversion:
    first_at: datetime
    revenue: float


def _conversions(
    team: Team,
    user: User | None,
    event: str,
    revenue_property: str | None,
    distinct_ids: list[str],
    first_send: dict[str, datetime],
    window: timedelta,
    start: datetime,
    end: datetime,
) -> dict[str, _Conversion]:
    """Each recipient's first conversion within `window` of their first send, and the revenue of those conversions.

    ClickHouse does the windowing and the sums, so a recipient comes back as one row however many events they did. A
    recipient with no person profile is keyed by distinct ID, the same way `transactional_email_results` keys their send.
    """
    revenue: ast.Expr = (
        ast.Call(
            name="toFloatOrNull",
            args=[ast.Call(name="toString", args=[ast.Field(chain=["properties", revenue_property])])],
        )
        if revenue_property
        else ast.Constant(value=None)
    )
    recipients = list(first_send)
    response = execute_hogql_query(
        """
        SELECT conversions.recipient, min(conversions.timestamp), sum(conversions.value)
        FROM ("""
        + _RECIPIENT_EVENTS
        + """) AS conversions
        INNER JOIN (
            SELECT tupleElement(send, 1) AS recipient, fromUnixTimestamp64Milli(tupleElement(send, 2)) AS sent_at
            FROM (SELECT arrayJoin(arrayZip({recipients}, {sent_at_ms})) AS send)
        ) AS sends ON conversions.recipient = sends.recipient
        WHERE conversions.timestamp >= sends.sent_at
          AND conversions.timestamp <= sends.sent_at + toIntervalSecond({window_seconds})
        GROUP BY conversions.recipient
        LIMIT {limit}
        """,
        team=team,
        user=user,
        placeholders={
            "revenue": revenue,
            "event": ast.Constant(value=event),
            "start": ast.Constant(value=start),
            "end": ast.Constant(value=end),
            "distinct_ids": ast.Constant(value=distinct_ids),
            "recipients": ast.Constant(value=recipients),
            "sent_at_ms": ast.Constant(
                value=[int(first_send[recipient].timestamp() * 1000) for recipient in recipients]
            ),
            "window_seconds": ast.Constant(value=int(window.total_seconds())),
            "limit": ast.Constant(value=len(recipients)),
        },
        query_type="transactional_email_results_conversions",
        workload=Workload.ONLINE,
    )
    return {
        recipient: _Conversion(first_at=first_at.astimezone(UTC), revenue=float(total or 0.0))
        for recipient, first_at, total in response.results or []
    }
