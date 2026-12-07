from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final, Literal
from uuid import UUID

from django.conf import settings
from django.db.models import BooleanField, ExpressionWrapper, F, Func, JSONField, QuerySet, Value

from posthog.schema import HogQLQueryModifiers

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.query_tagging import Feature, tag_queries
from posthog.dataclasses import frozen
from posthog.models import TaggedItem
from posthog.models.app_metrics2.sql import APP_METRICS2_TTL_DAYS
from posthog.models.event.new_events_schema import events_route_scope
from posthog.models.tagged_item_registry import object_column_for
from posthog.permissions import filter_visible_project_objects
from posthog.schema_enums import ProductKey

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.messaging.backend.facade.api import code_email_ids_by_workflow
from products.workflows.backend.facade.enums import (
    HogFlowOriginProduct,
    MessageChannel,
    MessagingAttentionReason,
    MessagingHealthStatus,
    MessagingOverviewKind,
    MessagingOverviewPreset,
    MessagingOverviewTab,
    WorkflowKind,
)
from products.workflows.backend.metrics import MIN_EVIDENCE_SAMPLE
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.services.batch_jobs import annotate_broadcast_status
from products.workflows.backend.services.email_health import team_email_sending_allowance
from products.workflows.backend.services.setup_status import team_email_sending_paused
from products.workflows.backend.services.workflow_classification import OWNED_ORIGIN_KINDS, channel_q, kind_q

APP_SOURCE: Final = "hog_flow"
MAX_RANGE: Final = timedelta(days=APP_METRICS2_TTL_DAYS)
HOURLY_UP_TO: Final = timedelta(hours=48)
DEFAULT_PAGE_SIZE: Final = 25
MAX_PAGE_SIZE: Final = 100
FAILURE_RATE_WARNING: Final = 0.05
MAX_ATTENTION_ROWS: Final = 10
FILTER_KEYS: Final = frozenset({"type", "channel", "status", "tag", "owner"})
MAX_FILTER_VALUE_LENGTH: Final = 255
MAX_FILTER_LENGTH: Final[int] = MAX_FILTER_VALUE_LENGTH + max(len(f"-{key}:") for key in FILTER_KEYS)

MESSAGE_KIND_BY_WORKFLOW_KIND: Final[Mapping[WorkflowKind, MessagingOverviewKind]] = {
    WorkflowKind.MESSAGING: MessagingOverviewKind.WORKFLOW,
    WorkflowKind.BROADCAST: MessagingOverviewKind.BROADCAST,
    WorkflowKind.TRANSACTIONAL_EMAIL: MessagingOverviewKind.TRANSACTIONAL,
    WorkflowKind.TRANSACTIONAL_PUSH: MessagingOverviewKind.TRANSACTIONAL,
}
MESSAGING_KINDS: Final = tuple(MESSAGE_KIND_BY_WORKFLOW_KIND)
REPORTED_CHANNELS: Final = (MessageChannel.EMAIL, MessageChannel.PUSH)

METRIC_BY_FIELD: Final[Mapping[str, str]] = {
    "email_sent": "email_sent",
    "email_untracked": "email_untracked",
    "email_delivered": "email_delivered",
    "email_opened": "email_opened",
    "email_clicked": "email_link_clicked",
    "email_bounced": "email_bounced",
    "email_bounced_hard": "email_bounced_hard",
    "email_complained": "email_blocked",
    "email_failed": "email_failed",
    "push_sent": "push_sent",
    "push_skipped": "push_skipped",
    "push_failed": "push_failed",
    "push_opened": "push_opened",
    "workflow_conversions": "conversion",
}
SPARKLINE_FIELDS: Final = ("email_sent", "push_sent", "email_bounced", "email_opened", "push_opened", "email_clicked")

Interval = Literal["hour", "day"]

_METRICS_FILTER: Final = """
    FROM app_metrics2
    WHERE team_id = %(team_id)s
    AND app_source = %(app_source)s
    AND app_source_id IN %(source_ids)s
    AND toStartOfHour(timestamp) >= toDateTime64(%(read_from)s, 6)
    AND toStartOfHour(timestamp) < toDateTime64(%(end)s, 6)
    AND metric_name IN %(metric_names)s
"""


PRESET_DAYS: Final[Mapping[MessagingOverviewPreset, int]] = {
    MessagingOverviewPreset.LAST_24_HOURS: 1,
    MessagingOverviewPreset.LAST_7_DAYS: 7,
    MessagingOverviewPreset.LAST_30_DAYS: 30,
    MessagingOverviewPreset.LAST_90_DAYS: 90,
}


@frozen
class OverviewWindow:
    start: datetime
    end: datetime
    interval: Interval
    previous_start: datetime | None


@frozen
class MessageFilter:
    key: str
    value: str
    negated: bool = False


class MessageFilterError(ValueError):
    pass


@frozen
class OverviewQuery:
    window: OverviewWindow
    workflow_ids: frozenset[str] | None = None
    tab: MessagingOverviewTab = MessagingOverviewTab.ALL
    search: str = ""
    filters: tuple[MessageFilter, ...] = ()
    limit: int = DEFAULT_PAGE_SIZE
    offset: int = 0


@frozen
class HedgehogProfile:
    use_as_profile: bool | None
    color: str | None
    accessories: tuple[str, ...] | None
    skin: str | None


@frozen
class MessagingOverviewCreator:
    uuid: UUID
    first_name: str
    last_name: str
    email: str
    hedgehog_config: HedgehogProfile | None

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


@frozen
class MetricCounts:
    email_sent: int = 0
    email_untracked: int = 0
    email_delivered: int = 0
    email_opened: int = 0
    email_clicked: int = 0
    email_bounced: int = 0
    email_bounced_hard: int = 0
    email_complained: int = 0
    email_failed: int = 0
    push_sent: int = 0
    push_skipped: int = 0
    push_failed: int = 0
    push_opened: int = 0
    workflow_conversions: int = 0

    @classmethod
    def from_metrics(cls, metrics: Mapping[str, int]) -> "MetricCounts":
        return cls(**{field: metrics.get(metric, 0) for field, metric in METRIC_BY_FIELD.items()})

    @property
    def tracked_email_sent(self) -> int:
        return max(self.email_sent - self.email_untracked, 0)

    @property
    def sent(self) -> int:
        return self.email_sent + self.push_sent

    @property
    def opened(self) -> int:
        return self.email_opened + self.push_opened

    @property
    def failed(self) -> int:
        return self.email_failed + self.push_failed


@frozen
class OverviewSeries:
    labels: tuple[datetime, ...]
    sent: tuple[int, ...]
    delivered: tuple[int, ...]
    opened: tuple[int, ...]
    clicked: tuple[int, ...]
    workflow_conversions: tuple[int, ...]


@frozen
class SendingAllowance:
    tier: int
    emails_per_day: int | None
    emails_sent_last_day: int


@frozen
class EmailHealth:
    status: MessagingHealthStatus
    status_reasons: tuple[MessagingAttentionReason, ...]
    emails_sent: int
    hard_bounce_rate: float | None
    complaint_rate: float | None
    failure_rate: float | None
    max_bounce_rate: float
    max_complaint_rate: float
    email_sending_paused: bool | None
    sending_allowance: SendingAllowance | None


@frozen
class MessageRow:
    workflow_id: str
    name: str
    kind: MessagingOverviewKind
    channels: tuple[MessageChannel, ...]
    status: str
    broadcast_state: str | None
    is_code_send: bool
    code_email_id: str | None
    template_id: str | None
    email_sending_paused: bool
    paused: bool
    updated_at: datetime
    needs_attention: bool
    attention_reasons: tuple[MessagingAttentionReason, ...]
    counts: MetricCounts
    sent_delta_pct: float | None
    created_by: MessagingOverviewCreator | None = None
    tags: tuple[str, ...] = ()
    sent_series: tuple[int, ...] | None = None
    bounce_series: tuple[int, ...] | None = None
    open_series: tuple[int, ...] | None = None
    click_series: tuple[int, ...] | None = None


@frozen
class FilterOption:
    workflow_id: str
    name: str
    kind: MessagingOverviewKind
    channels: tuple[MessageChannel, ...]


@frozen
class Highlight:
    workflow_id: str
    name: str
    kind: MessagingOverviewKind
    value: float


@frozen
class Highlights:
    top_volume: Highlight | None
    top_click_rate: Highlight | None
    top_conversions: Highlight | None
    watch_out: Highlight | None


@frozen
class MessagingOverview:
    date_from: datetime
    date_to: datetime
    interval: Interval
    totals: MetricCounts
    previous_totals: MetricCounts | None
    sent_delta_pct: float | None
    series: OverviewSeries
    health: EmailHealth
    highlights: Highlights
    tab_counts: Mapping[str, int]
    count: int
    messages: tuple[MessageRow, ...]
    attention: tuple[MessageRow, ...]
    filter_options: tuple[FilterOption, ...]
    available_tags: tuple[str, ...]
    available_owners: tuple[MessagingOverviewCreator, ...]


class OverviewRangeError(ValueError):
    pass


def resolve_window(
    *, now: datetime, preset: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None
) -> OverviewWindow:
    now = now.astimezone(UTC)
    current_hour_end = _floor_hour(now) + timedelta(hours=1)
    retention_start = _floor_day(now) - timedelta(days=APP_METRICS2_TTL_DAYS - 1)
    if date_from is not None:
        date_to = min((date_to or now).astimezone(UTC), now)
        if date_to <= date_from:
            raise OverviewRangeError("date_to must be after date_from.")
        start, end = _floor_hour(date_from.astimezone(UTC)), _ceil_hour(date_to)
        if start < retention_start:
            raise OverviewRangeError(f"date_from must be on or after {retention_start:%Y-%m-%d} UTC.")
        interval: Interval = "hour" if end - start <= HOURLY_UP_TO else "day"
    else:
        days = PRESET_DAYS[MessagingOverviewPreset(preset or MessagingOverviewPreset.LAST_7_DAYS)]
        end = current_hour_end
        if days == 1:
            start, interval = end - timedelta(days=1), "hour"
        else:
            start, interval = _floor_day(now) - timedelta(days=days - 1), "day"
    previous_start = start - (end - start)
    return OverviewWindow(
        start=start,
        end=end,
        interval=interval,
        previous_start=previous_start if previous_start >= retention_start else None,
    )


def parse_message_filters(items: Iterable[str]) -> tuple[MessageFilter, ...]:
    filters: list[MessageFilter] = []
    for item in items:
        text = item.strip()
        negated = text.startswith("-")
        key, separator, value = text.removeprefix("-").partition(":")
        key, value = key.strip().lower(), value.strip().lower()
        if not separator or key not in FILTER_KEYS or not value:
            raise MessageFilterError(
                f"Write each filter as key:value or -key:value, with a key from {', '.join(sorted(FILTER_KEYS))}."
            )
        if len(value) > MAX_FILTER_VALUE_LENGTH:
            raise MessageFilterError(f"Keep each filter value to at most {MAX_FILTER_VALUE_LENGTH} characters.")
        filters.append(MessageFilter(key=key, value=value, negated=negated))
    return tuple(filters)


def matches_filters(row: MessageRow, filters: Sequence[MessageFilter]) -> bool:
    wanted: dict[str, set[str]] = {}
    for message_filter in filters:
        if message_filter.negated:
            if message_filter.value in _filter_values(row, message_filter.key):
                return False
        else:
            wanted.setdefault(message_filter.key, set()).add(message_filter.value)
    return all(values & _filter_values(row, key) for key, values in wanted.items())


def _filter_values(row: MessageRow, key: str) -> frozenset[str]:
    if key == "type":
        values: set[str] = {row.kind.value}
    elif key == "channel":
        values = {channel.value for channel in row.channels}
    elif key == "status":
        values = {
            row.status,
            *([row.broadcast_state] if row.broadcast_state else []),
            *(["paused"] if row.paused else []),
        }
    elif key == "tag":
        values = set(row.tags)
    else:
        creator = row.created_by
        values = {str(creator.uuid), creator.email, creator.full_name} if creator else set()
    return frozenset(value.lower() for value in values if value)


def build_messaging_overview(
    *, team_id: int, viewer_user_id: int | None, can_read_project_wide: bool, query: OverviewQuery
) -> MessagingOverview:
    tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY, name="messaging_overview")
    flows = _visible_messaging_flows(team_id, viewer_user_id)
    can_read_project_wide = can_read_project_wide and _sees_every_flow(team_id, viewer_user_id)
    filter_options = tuple(
        FilterOption(workflow_id=flow.workflow_id, name=flow.name, kind=flow.kind, channels=flow.channels)
        for flow in flows
    )
    selected = [flow for flow in flows if query.workflow_ids is None or flow.workflow_id in query.workflow_ids]
    reader = _MetricsReader(team_id=team_id, window=query.window)
    sources = _sources_by_flow(team_id, [flow.workflow_id for flow in selected], query.window) if selected else {}

    flow_totals = reader.totals_by_flow(sources)
    current, previous = flow_totals.current, flow_totals.previous
    totals = _sum_counts(current.values())
    previous_totals = _sum_counts(previous.values()) if query.window.previous_start is not None else None

    rows = [
        _message_row(flow, current.get(flow.workflow_id, MetricCounts()), previous.get(flow.workflow_id), query.window)
        for flow in selected
    ]
    tab_counts = {tab.value: sum(1 for row in rows if _TAB_MEMBERSHIP[tab](row)) for tab in MessagingOverviewTab}
    search = query.search.strip().lower()
    listed = sorted(
        (
            row
            for row in rows
            if _TAB_MEMBERSHIP[query.tab](row)
            and (not search or search in row.name.lower())
            and matches_filters(row, query.filters)
        ),
        key=_list_order,
    )
    page = listed[query.offset : query.offset + query.limit]
    attention = sorted((row for row in rows if row.needs_attention), key=_list_order)[:MAX_ATTENTION_ROWS]
    sparklines = reader.sparklines({row.workflow_id: sources[row.workflow_id] for row in page})
    code_email_ids = _code_email_ids(team_id, [*page, *attention])

    return MessagingOverview(
        date_from=query.window.start,
        date_to=query.window.end,
        interval=query.window.interval,
        totals=totals,
        previous_totals=previous_totals,
        sent_delta_pct=_delta_pct(totals.sent, previous_totals.sent if previous_totals else None),
        series=reader.series(sources),
        health=_email_health(
            team_id=team_id,
            totals=totals,
            paused_workflows=any(row.email_sending_paused for row in rows),
            can_read_project_wide=can_read_project_wide,
        ),
        highlights=_highlights(rows),
        tab_counts=tab_counts,
        count=len(listed),
        messages=tuple(
            _page_row(row, sparklines[row.workflow_id], code_email_ids.get(row.workflow_id)) for row in page
        ),
        attention=tuple(replace(row, code_email_id=code_email_ids.get(row.workflow_id)) for row in attention),
        filter_options=filter_options,
        available_tags=tuple(sorted({tag for flow in flows for tag in flow.tags}, key=lambda tag: (tag.lower(), tag))),
        available_owners=_owners(flows),
    )


@frozen(order=True)
class _ListOrder:
    neg_sent: int
    lower_name: str
    workflow_id: str


def _list_order(row: MessageRow) -> _ListOrder:
    return _ListOrder(neg_sent=-row.counts.sent, lower_name=row.name.lower(), workflow_id=row.workflow_id)


def _owners(flows: Iterable["_Flow"]) -> tuple[MessagingOverviewCreator, ...]:
    owners = {flow.created_by.uuid: flow.created_by for flow in flows if flow.created_by is not None}
    return tuple(sorted(owners.values(), key=lambda owner: (owner.full_name.lower(), owner.email.lower())))


@frozen
class _Flow:
    workflow_id: str
    name: str
    kind: MessagingOverviewKind
    channels: tuple[MessageChannel, ...]
    status: str
    disabled_from_active: bool
    email_sending_paused: bool
    broadcast_state: str | None
    origin_product: str | None
    template_id: str | None
    updated_at: datetime
    created_by: MessagingOverviewCreator | None
    tags: tuple[str, ...]


def _sees_every_flow(team_id: int, viewer_user_id: int | None) -> bool:
    if viewer_user_id is None:
        return True
    resource = Resource(type=ResourceType.HOG_FLOW, project_id=team_id)
    view = authorization.list_objects(
        resource=resource, action=Action.VIEW, subject=Subject(user_id=viewer_user_id), creator_exempt=True
    )
    if not (view.complete and view.excluded):
        return False
    if not view.ids:
        return True
    # A deleted workflow has no row, so its creator is unknown and its denial still counts.
    creators = {
        str(flow_id): created_by_id
        for flow_id, created_by_id in HogFlow.objects.filter(team_id=team_id, id__in=view.ids).values_list(
            "id", "created_by_id"
        )
    }
    return all(view.allows(flow_id, created_by_user_id=creators.get(flow_id)) for flow_id in view.ids)


def _visible_messaging_flows(team_id: int, viewer_user_id: int | None) -> list[_Flow]:
    queryset: QuerySet[HogFlow] = (
        HogFlow.objects.filter(team_id=team_id).exclude(status=HogFlow.State.ARCHIVED).filter(kind_q(MESSAGING_KINDS))
    )
    if viewer_user_id is not None:
        queryset = filter_visible_project_objects(
            queryset, team_id=team_id, include_all_if_admin=False, user_id=viewer_user_id
        )
    queryset = annotate_broadcast_status(queryset).annotate(
        **{
            f"sends_{channel.value}": ExpressionWrapper(channel_q(channel), output_field=BooleanField())
            for channel in REPORTED_CHANNELS
        },
        template_uuid=Func(
            F("actions"),
            Value("$[*].config.template_uuid"),
            function="jsonb_path_query_first",
            output_field=JSONField(),
        ),
    )
    rows = queryset.values(
        "id",
        "name",
        "status",
        "origin_product",
        "disabled_from_active",
        "email_sending_paused_at",
        "broadcast_status",
        "template_uuid",
        "updated_at",
        "created_by__uuid",
        "created_by__first_name",
        "created_by__last_name",
        "created_by__email",
        "created_by__hedgehog_config",
        *(f"sends_{channel.value}" for channel in REPORTED_CHANNELS),
    )
    flows = list(rows)
    tags = _tags_by_flow([row["id"] for row in flows])
    return [_to_flow(row, tags.get(str(row["id"]), ())) for row in flows]


def _tags_by_flow(flow_ids: Sequence[object]) -> dict[str, tuple[str, ...]]:
    if not flow_ids:
        return {}
    names: dict[str, set[str]] = {}
    for flow_id, name in TaggedItem.objects.for_objects(HogFlow, flow_ids).values_list(
        object_column_for(HogFlow), "tag__name"
    ):
        names.setdefault(str(flow_id), set()).add(name)
    return {flow_id: tuple(sorted(tags, key=lambda tag: (tag.lower(), tag))) for flow_id, tags in names.items()}


def _creator(row: Mapping[str, object]) -> MessagingOverviewCreator | None:
    uuid = row["created_by__uuid"]
    if not isinstance(uuid, UUID):
        return None
    return MessagingOverviewCreator(
        uuid=uuid,
        first_name=str(row["created_by__first_name"] or ""),
        last_name=str(row["created_by__last_name"] or ""),
        email=str(row["created_by__email"] or ""),
        hedgehog_config=_hedgehog_profile(row["created_by__hedgehog_config"]),
    )


def _hedgehog_profile(config: object) -> HedgehogProfile | None:
    if not isinstance(config, dict) or not config:
        return None
    # Version 2 configs keep the look under actor_options, as UserBasicSerializer reads them.
    look = (config.get("actor_options") or {}) if config.get("version") == 2 else config
    if not isinstance(look, dict):
        return None
    accessories = look.get("accessories")
    return HedgehogProfile(
        use_as_profile=config.get("use_as_profile"),
        color=look.get("color"),
        accessories=tuple(str(item) for item in accessories) if isinstance(accessories, list) else None,
        skin=look.get("skin"),
    )


def _to_flow(row: Mapping[str, object], tags: tuple[str, ...]) -> _Flow:
    channels = tuple(channel for channel in REPORTED_CHANNELS if row[f"sends_{channel.value}"])
    origin_product = row["origin_product"] if isinstance(row["origin_product"], str) else None
    workflow_kind = OWNED_ORIGIN_KINDS.get(origin_product or "", WorkflowKind.MESSAGING)
    kind = MESSAGE_KIND_BY_WORKFLOW_KIND[workflow_kind]
    template_uuid = row["template_uuid"]
    updated_at = row["updated_at"]
    assert isinstance(updated_at, datetime)
    return _Flow(
        workflow_id=str(row["id"]),
        name=str(row["name"] or ""),
        kind=kind,
        channels=channels,
        status=str(row["status"]),
        disabled_from_active=bool(row["disabled_from_active"]),
        email_sending_paused=row["email_sending_paused_at"] is not None,
        broadcast_state=str(row["broadcast_status"])
        if kind == MessagingOverviewKind.BROADCAST and row["broadcast_status"]
        else None,
        origin_product=origin_product,
        template_id=template_uuid
        if origin_product == HogFlowOriginProduct.TRANSACTIONAL_EMAILS and isinstance(template_uuid, str)
        else None,
        updated_at=updated_at,
        created_by=_creator(row),
        tags=tags,
    )


def _sources_by_flow(team_id: int, workflow_ids: Sequence[str], window: OverviewWindow) -> dict[str, tuple[str, ...]]:
    sources: dict[str, list[str]] = {workflow_id: [workflow_id] for workflow_id in workflow_ids}
    for batch_job_id, hog_flow_id in HogFlowBatchJob.objects.filter(
        team_id=team_id,
        hog_flow_id__in=workflow_ids,
        created_at__gte=window.end - MAX_RANGE,
        created_at__lt=window.end,
    ).values_list("id", "hog_flow_id"):
        sources[str(hog_flow_id)].append(str(batch_job_id))
    return {workflow_id: tuple(ids) for workflow_id, ids in sources.items()}


@frozen
class _FlowTotals:
    current: dict[str, MetricCounts]
    previous: dict[str, MetricCounts]


class _MetricsReader:
    def __init__(self, *, team_id: int, window: OverviewWindow) -> None:
        self.team_id = team_id
        self.window = window
        self.labels = _bucket_starts(window)

    def totals_by_flow(self, sources: Mapping[str, Sequence[str]]) -> _FlowTotals:
        if not sources:
            return _FlowTotals(current={}, previous={})
        flow_by_source = _flow_by_source(sources)
        rows = self._execute(
            f"""
            SELECT
                app_source_id,
                metric_name,
                sumIf(count, toStartOfHour(timestamp) >= toDateTime64(%(start)s, 6)) AS current,
                sumIf(count, toStartOfHour(timestamp) < toDateTime64(%(start)s, 6)) AS previous
            {_METRICS_FILTER}
            GROUP BY app_source_id, metric_name
            """,
            source_ids=list(flow_by_source),
            metric_names=list(METRIC_BY_FIELD.values()),
            read_from=_ch_time(self.window.previous_start or self.window.start),
        )
        current: dict[str, dict[str, int]] = {}
        previous: dict[str, dict[str, int]] = {}
        for source_id, metric_name, current_count, previous_count in rows:
            flow_id = flow_by_source[source_id]
            _add(current.setdefault(flow_id, {}), metric_name, current_count)
            _add(previous.setdefault(flow_id, {}), metric_name, previous_count)
        return _FlowTotals(
            current={flow_id: MetricCounts.from_metrics(metrics) for flow_id, metrics in current.items()},
            previous={flow_id: MetricCounts.from_metrics(metrics) for flow_id, metrics in previous.items()},
        )

    def series(self, sources: Mapping[str, Sequence[str]]) -> OverviewSeries:
        by_bucket: dict[datetime, dict[str, int]] = {}
        if sources:
            for bucket, metric_name, count in self._execute(
                f"""
                SELECT {self._bucket_expr()} AS bucket, metric_name, sum(count)
                {_METRICS_FILTER}
                GROUP BY bucket, metric_name
                """,
                source_ids=list(_flow_by_source(sources)),
                metric_names=list(METRIC_BY_FIELD.values()),
            ):
                _add(by_bucket.setdefault(_naive(bucket), {}), metric_name, count)
        points = [MetricCounts.from_metrics(by_bucket.get(_naive(label), {})) for label in self.labels]
        return OverviewSeries(
            labels=self.labels,
            sent=tuple(point.sent for point in points),
            delivered=tuple(point.email_delivered for point in points),
            opened=tuple(point.opened for point in points),
            clicked=tuple(point.email_clicked for point in points),
            workflow_conversions=tuple(point.workflow_conversions for point in points),
        )

    def sparklines(self, sources: Mapping[str, Sequence[str]]) -> dict[str, list[MetricCounts]]:
        if not sources:
            return {}
        flow_by_source = _flow_by_source(sources)
        by_flow: dict[str, dict[datetime, dict[str, int]]] = {}
        for source_id, bucket, metric_name, count in self._execute(
            f"""
            SELECT app_source_id, {self._bucket_expr()} AS bucket, metric_name, sum(count)
            {_METRICS_FILTER}
            GROUP BY app_source_id, bucket, metric_name
            """,
            source_ids=list(flow_by_source),
            metric_names=[METRIC_BY_FIELD[field] for field in SPARKLINE_FIELDS],
        ):
            buckets = by_flow.setdefault(flow_by_source[source_id], {})
            _add(buckets.setdefault(_naive(bucket), {}), metric_name, count)
        return {
            flow_id: [
                MetricCounts.from_metrics(by_flow.get(flow_id, {}).get(_naive(label), {})) for label in self.labels
            ]
            for flow_id in sources
        }

    def _bucket_expr(self) -> str:
        return "toStartOfHour(timestamp)" if self.window.interval == "hour" else "toStartOfDay(timestamp, 'UTC')"

    @events_route_scope(HogQLQueryModifiers(useNewEventsSchema=False))
    def _execute(self, sql: str, **params: object) -> list[tuple]:
        rows = sync_execute(
            sql,
            {
                "team_id": self.team_id,
                "app_source": APP_SOURCE,
                "start": _ch_time(self.window.start),
                "read_from": _ch_time(self.window.start),
                "end": _ch_time(self.window.end),
                **params,
            },
            workload=Workload.ONLINE,
            team_id=self.team_id,
        )
        if not isinstance(rows, list):
            raise ValueError("Unexpected results from ClickHouse")
        return rows


def _message_row(
    flow: _Flow, counts: MetricCounts, previous: MetricCounts | None, window: OverviewWindow
) -> MessageRow:
    reasons = _attention_reasons(flow, counts)
    return MessageRow(
        workflow_id=flow.workflow_id,
        name=flow.name,
        kind=flow.kind,
        channels=flow.channels,
        status=flow.status,
        broadcast_state=flow.broadcast_state,
        is_code_send=flow.origin_product == HogFlowOriginProduct.TRANSACTIONAL_EMAIL_KEYS,
        code_email_id=None,
        template_id=flow.template_id,
        email_sending_paused=flow.email_sending_paused,
        paused=flow.email_sending_paused or (flow.status == HogFlow.State.DRAFT and flow.disabled_from_active),
        updated_at=flow.updated_at,
        needs_attention=bool(reasons),
        attention_reasons=reasons,
        counts=counts,
        sent_delta_pct=_delta_pct(counts.sent, (previous or MetricCounts()).sent)
        if window.previous_start is not None
        else None,
        created_by=flow.created_by,
        tags=flow.tags,
    )


def _attention_reasons(flow: _Flow, counts: MetricCounts) -> tuple[MessagingAttentionReason, ...]:
    reasons: list[MessagingAttentionReason] = []
    if flow.email_sending_paused:
        reasons.append(MessagingAttentionReason.EMAIL_SENDING_PAUSED)
    if flow.broadcast_state in ("failed", "partially_sent"):
        reasons.append(MessagingAttentionReason.BROADCAST_FAILED)
    if counts.email_sent >= MIN_EVIDENCE_SAMPLE:
        if counts.email_bounced_hard / counts.email_sent >= settings.WORKFLOWS_EMAIL_TIER_MAX_BOUNCE_RATE:
            reasons.append(MessagingAttentionReason.BOUNCE_RATE_HIGH)
        if counts.email_complained / counts.email_sent >= settings.WORKFLOWS_EMAIL_TIER_MAX_COMPLAINT_RATE:
            reasons.append(MessagingAttentionReason.COMPLAINT_RATE_HIGH)
    attempts = counts.sent + counts.failed
    if attempts >= MIN_EVIDENCE_SAMPLE and counts.failed / attempts >= FAILURE_RATE_WARNING:
        reasons.append(MessagingAttentionReason.FAILURE_RATE_HIGH)
    return tuple(reasons)


_TAB_MEMBERSHIP: Final[Mapping[MessagingOverviewTab, Callable[[MessageRow], bool]]] = {
    MessagingOverviewTab.ALL: lambda row: True,
    MessagingOverviewTab.NEEDS_ATTENTION: lambda row: row.needs_attention,
    MessagingOverviewTab.PAUSED: lambda row: row.paused,
    MessagingOverviewTab.DRAFTS: lambda row: row.status == HogFlow.State.DRAFT and not row.paused,
    MessagingOverviewTab.SCHEDULED: lambda row: row.broadcast_state == "scheduled" and not row.paused,
    MessagingOverviewTab.LIVE: lambda row: (
        row.status == HogFlow.State.ACTIVE and row.broadcast_state in (None, "sending") and not row.paused
    ),
}


def _email_health(
    *, team_id: int, totals: MetricCounts, paused_workflows: bool, can_read_project_wide: bool
) -> EmailHealth:
    sent, attempted = totals.email_sent, totals.email_sent + totals.email_failed
    max_bounce_rate = settings.WORKFLOWS_EMAIL_TIER_MAX_BOUNCE_RATE
    max_complaint_rate = settings.WORKFLOWS_EMAIL_TIER_MAX_COMPLAINT_RATE
    hard_bounce_rate = _rate(totals.email_bounced_hard, sent)
    complaint_rate = _rate(totals.email_complained, sent)
    failure_rate = _rate(totals.email_failed, attempted)
    sending_paused = team_email_sending_paused(team_id) if can_read_project_wide else None
    allowance = team_email_sending_allowance(team_id) if can_read_project_wide else None

    critical = [MessagingAttentionReason.EMAIL_SENDING_PAUSED] if sending_paused else []
    warning = [MessagingAttentionReason.WORKFLOW_EMAIL_PAUSED] if paused_workflows else []
    if failure_rate is not None and attempted >= MIN_EVIDENCE_SAMPLE and failure_rate >= FAILURE_RATE_WARNING:
        warning.append(MessagingAttentionReason.FAILURE_RATE_HIGH)
    if sent >= MIN_EVIDENCE_SAMPLE:
        for reason, rate, limit in (
            (MessagingAttentionReason.BOUNCE_RATE_HIGH, hard_bounce_rate, max_bounce_rate),
            (MessagingAttentionReason.COMPLAINT_RATE_HIGH, complaint_rate, max_complaint_rate),
        ):
            if rate is not None and rate >= limit:
                critical.append(reason)
            elif rate is not None and rate >= limit / 2:
                warning.append(reason)
    if critical:
        status, reasons = MessagingHealthStatus.CRITICAL, (*critical, *warning)
    elif warning:
        status, reasons = MessagingHealthStatus.WARNING, tuple(warning)
    else:
        status, reasons = (MessagingHealthStatus.HEALTHY if sent > 0 else MessagingHealthStatus.NO_DATA), ()

    return EmailHealth(
        status=status,
        status_reasons=reasons,
        emails_sent=sent,
        hard_bounce_rate=hard_bounce_rate,
        complaint_rate=complaint_rate,
        failure_rate=failure_rate,
        max_bounce_rate=max_bounce_rate,
        max_complaint_rate=max_complaint_rate,
        email_sending_paused=sending_paused,
        sending_allowance=SendingAllowance(
            tier=allowance.tier,
            emails_per_day=allowance.emails_per_day if allowance.enforced else None,
            emails_sent_last_day=allowance.emails_sent_last_day,
        )
        if allowance is not None
        else None,
    )


def _highlights(rows: Sequence[MessageRow]) -> Highlights:
    def best(candidates: Iterable[tuple[float, MessageRow]]) -> Highlight | None:
        ranked = [(value, row) for value, row in candidates if value > 0]
        if not ranked:
            return None
        value, row = max(ranked, key=lambda pair: (pair[0], pair[1].counts.sent, pair[1].workflow_id))
        return Highlight(workflow_id=row.workflow_id, name=row.name, kind=row.kind, value=value)

    def worst_rate(row: MessageRow) -> float:
        bounce = _rate(row.counts.email_bounced_hard, row.counts.email_sent) or 0.0
        failure = _rate(row.counts.failed, row.counts.sent + row.counts.failed) or 0.0
        return max(bounce, failure)

    return Highlights(
        top_volume=best((row.counts.sent, row) for row in rows),
        top_click_rate=best(
            (row.counts.email_clicked / row.counts.tracked_email_sent, row)
            for row in rows
            if row.counts.tracked_email_sent >= MIN_EVIDENCE_SAMPLE
        ),
        top_conversions=best((row.counts.workflow_conversions, row) for row in rows),
        watch_out=best((worst_rate(row), row) for row in rows if row.needs_attention),
    )


def _code_email_ids(team_id: int, page: Sequence[MessageRow]) -> dict[str, str]:
    workflow_ids = [UUID(row.workflow_id) for row in page if row.is_code_send]
    return code_email_ids_by_workflow(team_id, workflow_ids) if workflow_ids else {}


def _page_row(row: MessageRow, points: Sequence[MetricCounts], code_email_id: str | None) -> MessageRow:
    return replace(
        row,
        code_email_id=code_email_id,
        sent_series=tuple(point.sent for point in points),
        bounce_series=tuple(point.email_bounced for point in points),
        open_series=tuple(point.opened for point in points),
        click_series=tuple(point.email_clicked for point in points),
    )


def _sum_counts(counts: Iterable[MetricCounts]) -> MetricCounts:
    items = list(counts)
    return MetricCounts(**{field: sum(getattr(item, field) for item in items) for field in METRIC_BY_FIELD})


def _flow_by_source(sources: Mapping[str, Sequence[str]]) -> dict[str, str]:
    return {source_id: flow_id for flow_id, source_ids in sources.items() for source_id in source_ids}


def _bucket_starts(window: OverviewWindow) -> tuple[datetime, ...]:
    step = timedelta(hours=1) if window.interval == "hour" else timedelta(days=1)
    bucket = window.start if window.interval == "hour" else _floor_day(window.start)
    labels: list[datetime] = []
    while bucket < window.end:
        labels.append(bucket)
        bucket += step
    return tuple(labels)


def _delta_pct(current: int, previous: int | None) -> float | None:
    if previous is None or previous == 0:
        return None
    return round((current - previous) / previous * 100, 1)


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole > 0 else None


def _add(metrics: dict[str, int], name: str, count: int) -> None:
    metrics[name] = metrics.get(name, 0) + int(count)


def _floor_hour(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def _ceil_hour(value: datetime) -> datetime:
    floored = _floor_hour(value)
    return floored if floored == value else floored + timedelta(hours=1)


def _floor_day(value: datetime) -> datetime:
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _naive(value: datetime) -> datetime:
    return value.replace(tzinfo=None)


def _ch_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
