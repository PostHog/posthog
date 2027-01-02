import json
import uuid
import hashlib
import dataclasses
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from django.conf import settings
from django.db import transaction
from django.db.models import Func, Q, QuerySet, Value
from django.utils import timezone

import pydantic
import structlog
import temporalio
import posthoganalytics
from temporalio.common import WorkflowIDReusePolicy

from posthog.hogql import ast
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.exceptions import QuotaLimitExceeded
from posthog.helpers.tiktoken_encoding import LLM_TOKEN_COUNT_PROXY_MODEL, get_tiktoken_encoding_for_model
from posthog.integrations import IntegrationManager
from posthog.models import Team, User
from posthog.sync import database_sync_to_async, database_sync_to_async_pool
from posthog.temporal.common.client import async_connect

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.signals.backend.activity_logging import log_source_configs_disabled
from products.signals.backend.activity_summary import (
    read as activity_summary_read,
    render as activity_summary_render,
    search as activity_summary_search,
)
from products.signals.backend.activity_summary.prompt import ActivitySummaryMode as ActivitySummaryMode
from products.signals.backend.activity_summary.read import (
    ActivitySummaryStatus as ActivitySummaryStatus,
    ActivitySummaryTheme as ActivitySummaryTheme,
    ActivitySummaryVersionView as ActivitySummaryVersionView,
    ActivitySummaryView as ActivitySummaryView,
)
from products.signals.backend.activity_summary.search import (
    ActivitySummarySearchResult as ActivitySummarySearchResult,
    MatchKind as MatchKind,
    search_summaries,
)
from products.signals.backend.anomaly_scores import search as anomaly_search
from products.signals.backend.anomaly_scores.read import AnomalyJudgeKind as AnomalyJudgeKind
from products.signals.backend.anomaly_scores.search import (
    VIEWED_WITHIN_DAYS as VIEWED_WITHIN_DAYS,
    AnomalyDashboardNotFound as AnomalyDashboardNotFound,
    AnomalyGroupBy as AnomalyGroupBy,
    AnomalyHistoryFilters as AnomalyHistoryFilters,
    AnomalyInsightHistory as AnomalyInsightHistory,
    AnomalyInterval as AnomalyInterval,
    AnomalyOrder as AnomalyOrder,
    AnomalySearchFilters as AnomalySearchFilters,
    AnomalySearchResult as AnomalySearchResult,
    AnomalySeriesPoints as AnomalySeriesPoints,
    AnomalySeriesRef as AnomalySeriesRef,
)
from products.signals.backend.artefact_schemas import (
    SIGNALS_PRODUCT,
    # Re-exported so the Slack mention handler can label the task it starts from a report's
    # notification thread without naming the relationship vocabulary itself.
    TASK_RUN_TYPE_DISCUSSION as TASK_RUN_TYPE_DISCUSSION,
    TASK_RUN_TYPE_IMPLEMENTATION,
)
from products.signals.backend.briefing_reports import (
    IMPLEMENTATION_PR_STATES as IMPLEMENTATION_PR_STATES,
    BriefingReportDetails as BriefingReportDetails,
    BriefingReportRelation as BriefingReportRelation,
    report_details as report_details,
    report_ids_naming_user as report_ids_naming_user,
)
from products.signals.backend.contracts import DIRECT_STEERABLE_SOURCES, SIGNAL_VARIANT_LOOKUP, SignalRemediation
from products.signals.backend.enums import SIGNAL_SOURCE_PRODUCT_LABELS, SignalSourceProduct
from products.signals.backend.facade.source_scouts import (
    SOURCE_TEMPLATE_HASH_METADATA_KEY,
    SOURCE_TEMPLATE_METADATA_KEY,
)
from products.signals.backend.github_recovery import SIGNAL_BACKLOG_WINDOW
from products.signals.backend.hybrid_search import (
    SearchMode as SearchMode,
    SemanticSearchUnavailable as SemanticSearchUnavailable,
)
from products.signals.backend.inbox_summary import (
    INBOX_SUMMARY_PERIOD as INBOX_SUMMARY_PERIOD,
    generated_pull_requests,
)
from products.signals.backend.models import (
    SignalReport,
    SignalReportPullRequest,
    SignalReportSlackThread,
    SignalScoutConfig,
    SignalScoutRun,
    SignalSourceConfig,
)
from products.signals.backend.report_access import may_read_reports as may_read_reports
from products.signals.backend.report_actionability_repair import RepairedBatch, repair_latest_actionability
from products.signals.backend.report_metric_access import (
    # Re-exported so the Today briefing reads report metrics with the viewer's access, as the Inbox does.
    ReportMetricAccessPolicy as ReportMetricAccessPolicy,
)
from products.signals.backend.report_metrics import (
    # Re-exported so the Today briefing can serialize metric snapshots with the inbox's vocabulary.
    REPORT_METRIC_KINDS as REPORT_METRIC_KINDS,
    REPORT_METRIC_ROLES as REPORT_METRIC_ROLES,
    REPORT_METRIC_VALUE_FORMATS as REPORT_METRIC_VALUE_FORMATS,
    ReportMetricSnapshot as ReportMetricSnapshot,
)
from products.signals.backend.report_page_source import (
    ReportArtefactText as ReportArtefactText,
    ReportPageSource as ReportPageSource,
    ReportSignal as ReportSignal,
    report_agent_texts as report_agent_texts,
    report_page_source as report_page_source,
)
from products.signals.backend.report_sections import (
    ReportSections as ReportSections,
    report_sections as report_sections,
)
from products.signals.backend.report_urls import (
    ReportLinkSource as ReportLinkSource,
    report_path as report_path,
)
from products.signals.backend.scout_harness.create_access import can_create_scout
from products.signals.backend.scout_harness.limits import (
    # Re-exported so a workflow step's note is capped at the same length as a manual run's note.
    MAX_RUN_NOTE_CHARS as MAX_RUN_NOTE_CHARS,
)
from products.signals.backend.scout_harness.run_gates import (
    # Re-exported so the workflows endpoint can branch on why a fire was refused without reaching
    # into the scout harness. Every decision behind them stays Signals-side.
    ScoutRunRejectionKind as ScoutRunRejectionKind,
)
from products.signals.backend.scout_harness.workflow_runs import (
    WorkflowScoutRunQueued as WorkflowScoutRunQueued,
    WorkflowScoutRunRejected as WorkflowScoutRunRejected,
    WorkflowScoutRunStarted as WorkflowScoutRunStarted,
    # Facade entrypoint for a workflow's "Run scout" step: the workflows endpoint proves which
    # workflow is firing, and everything after that (enrolment, budget, quota, the paused-scout
    # rule, the workflow cooldown, single-flight, dispatch) happens here.
    start_workflow_scout_run as start_workflow_scout_run,
)
from products.signals.backend.scout_skill_variant_access import skill_variant_for_run
from products.signals.backend.signal_metadata import SourceSliceSignalStats, fetch_signal_stats_for_source_slice
from products.signals.backend.spend import complete_signal_pipeline, finalized_signal_ids, signal_id_for
from products.signals.backend.spend_billing import system_source_exempt

# Re-exported for external products (tasks presentation catches it around facade create_task).
from products.signals.backend.task_run_artefacts import ReportTaskCapExceeded as ReportTaskCapExceeded
from products.signals.backend.trial.policy import TrialRefused
from products.signals.backend.trial.signals import admit_signal
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.access import is_sandbox_run_request

if TYPE_CHECKING:
    from products.tasks.backend.facade.repo_selection import RepoSelectionResult

logger = structlog.get_logger(__name__)

MAX_SIGNAL_DESCRIPTION_TOKENS = 8000
MAX_SIGNAL_REMEDIATION_TOKENS = 16000

ActivitySummaryProductKey = activity_summary_render.Product
ACTIVITY_SUMMARY_VERSIONS_DEFAULT_LIMIT = activity_summary_read.DEFAULT_VERSIONS_LIMIT
ACTIVITY_SUMMARY_SEARCH_DEFAULT_LIMIT = activity_summary_search.DEFAULT_LIMIT
ACTIVITY_SUMMARY_SEARCH_MAX_LIMIT = activity_summary_search.MAX_LIMIT
ACTIVITY_SUMMARY_SEARCH_MAX_OFFSET = activity_summary_search.MAX_OFFSET
ActivitySummaryObjectFilter = activity_summary_search.ObjectFilter
ActivitySummaryObjectRelation = activity_summary_search.ObjectRelation
ActivitySummaryObjectSource = activity_summary_search.SummaryObjectRelation
ACTIVITY_SUMMARY_SEARCH_MAX_ACTIVE_SINCE_DAYS = activity_summary_search.MAX_ACTIVE_SINCE_DAYS


@frozen
class InboxSummaryPullRequest:
    repository: str
    number: int
    url: str


@frozen
class InboxSummaryPerson:
    id: int
    login: str


@frozen
class InboxSummary:
    period_start: datetime
    period_end: datetime
    merged_pr_count: int
    people_count: int | None
    participation_complete: bool
    pull_requests: tuple[InboxSummaryPullRequest, ...]
    people: tuple[InboxSummaryPerson, ...] | None


def get_inbox_summary(*, team_id: int, user: object | None = None, service_auth: bool = False) -> InboxSummary:
    task_filter: Q | None = None
    if service_auth:
        can_read_summary = True
    elif isinstance(user, User):
        access = tasks_facade.task_access_scope(team_id=team_id, user=user)
        task_filter = tasks_facade.visible_tasks_q(access.user_id, relation="task")
        if not access.has_resource_access:
            task_filter &= Q(task_id__in=access.allowed_ids) | Q(task__created_by_id=access.user_id)
        elif access.blocked_ids:
            task_filter &= ~(Q(task_id__in=access.blocked_ids) & ~Q(task__created_by_id=access.user_id))
        can_read_summary = True
    else:
        can_read_summary = False

    period_end = timezone.now()
    period_start = period_end - INBOX_SUMMARY_PERIOD
    # Keep the indexed merge-window lookup separate so the JSON-backed provenance check runs only for recent PRs.
    candidate_rows = (
        list(
            SignalReportPullRequest.objects.for_team(team_id)
            .filter(state="merged", merged_at__gte=period_start, merged_at__lt=period_end)
            .values(
                "id",
                "number",
                "participant_ids",
                "participant_logins",
                "participants_synced_at",
                "repository",
                "url",
            )
            .order_by("-merged_at", "repository", "number")
        )
        if can_read_summary
        else []
    )
    generated_ids = (
        set(
            generated_pull_requests(team_id, task_filter=task_filter)
            .filter(id__in=[row["id"] for row in candidate_rows])
            .values_list("id", flat=True)
        )
        if candidate_rows
        else set()
    )
    participation_complete = True
    people_by_id: dict[int, str] = {}
    pull_requests: list[InboxSummaryPullRequest] = []
    for row in candidate_rows:
        if row["id"] not in generated_ids:
            continue
        pull_requests.append(
            InboxSummaryPullRequest(repository=row["repository"], number=row["number"], url=row["url"])
        )
        participant_ids = row["participant_ids"]
        participant_logins = row["participant_logins"]
        if (
            participant_ids is None
            or participant_logins is None
            or row["participants_synced_at"] is None
            or len(participant_ids) != len(participant_logins)
        ):
            participation_complete = False
        else:
            for participant_id, login in zip(participant_ids, participant_logins, strict=True):
                people_by_id.setdefault(participant_id, login)
    people = tuple(
        InboxSummaryPerson(id=participant_id, login=login)
        for participant_id, login in sorted(people_by_id.items(), key=lambda item: (item[1].lower(), item[0]))
    )
    return InboxSummary(
        period_start=period_start,
        period_end=period_end,
        merged_pr_count=len(pull_requests),
        people_count=len(people) if participation_complete else None,
        participation_complete=participation_complete,
        pull_requests=tuple(pull_requests),
        people=people if participation_complete else None,
    )


def get_activity_summary(*, team: Team, user_id: int) -> ActivitySummaryView | None:
    """The user's own activity summary in this project, or None when the flag payload does not enroll the team."""
    return activity_summary_read.get_summary(team, user_id)


def list_activity_summary_versions(
    *, team: Team, user_id: int, limit: int, version: int | None = None
) -> list[ActivitySummaryVersionView] | None:
    """The user's own summary versions, newest first, or None when the flag payload does not enroll the team."""
    return activity_summary_read.list_versions(team, user_id, limit=limit, version=version)


def search_activity_summaries(
    *,
    team: Team,
    query: str | None,
    search_mode: SearchMode,
    object_filter: ActivitySummaryObjectFilter | None,
    product: str | None,
    mode: str | None,
    active_since_days: int | None,
    user_uuids: list[str],
    exclude_user_uuids: list[str],
    include_profile: bool,
    limit: int,
    offset: int,
) -> ActivitySummarySearchResult | None:
    """The project members whose activity summary matches `query` and every filter, or None when search is off for the team."""
    return search_summaries(
        team,
        query=query,
        search_mode=search_mode,
        object_filter=object_filter,
        product=product,
        mode=mode,
        active_since_days=active_since_days,
        user_uuids=user_uuids,
        exclude_user_uuids=exclude_user_uuids,
        include_profile=include_profile,
        limit=limit,
        offset=offset,
    )


def search_anomalies(*, team: Team, user: User, filters: AnomalySearchFilters, now: datetime) -> AnomalySearchResult:
    """The anomaly rate of each scored insight series the user can read, most anomalous first."""
    return anomaly_search.search(team, user, filters, now)


def get_anomaly_series_points(
    *, team: Team, user: User, series: Sequence[AnomalySeriesRef], now: datetime
) -> list[AnomalySeriesPoints]:
    """The chart points of each requested series the user can read, over the chart window of its interval."""
    return anomaly_search.chart_points(team, user, series, now)


def get_anomaly_insight_history(
    *, team: Team, user: User, filters: AnomalyHistoryFilters, now: datetime
) -> AnomalyInsightHistory | None:
    """Every scored series of one insight with its buckets, or None when the user cannot read the insight."""
    return anomaly_search.insight_history(team, user, filters, now)


@frozen
class ScoutTrialSkill:
    name: str
    version: int
    body: str = dataclasses.field(repr=False)


def get_scout_trial_skill_override(*, team_id: int, task_id: uuid.UUID, token_id: uuid.UUID) -> ScoutTrialSkill | None:
    from products.signals.backend.scout_harness.trial_launch import (  # noqa: PLC0415 -- trial tools import the shared Signals facade
        bound_trial_run,
        read_trial_launch,
    )

    run = bound_trial_run(team_id, task_id)
    if (
        run is None
        or run.metadata is None
        or not is_sandbox_run_request(
            team_id=team_id, task_id=str(task_id), run_id=str(run.task_run_id), token_id=token_id
        )
    ):
        return None
    launch = read_trial_launch(team_id, run.metadata["scout_trial"]["launch_id"])
    if launch.skill_name != run.skill_name or launch.skill_version != run.skill_version:
        return None
    return ScoutTrialSkill(name=launch.skill_name, version=launch.skill_version, body=launch.skill_body)


@frozen
class ScoutSkillVariantFile:
    path: str
    content: str = dataclasses.field(repr=False)
    sha256: str
    size: int
    line_count: int
    char_count: int


@frozen
class ScoutRunSkillVariant:
    name: str
    version: int
    # None keeps the stored body.
    body: str | None = dataclasses.field(repr=False)
    # Each file replaces the stored file at its path, or adds a file the stored row does not have.
    files: tuple[ScoutSkillVariantFile, ...] = dataclasses.field(repr=False)

    def file_content(self, path: str) -> str | None:
        return next((file.content for file in self.files if file.path == path), None)


def get_scout_run_skill_variant(
    *, team_id: int, task_id: uuid.UUID, token_id: uuid.UUID, skill_name: str
) -> ScoutRunSkillVariant | None:
    """The skill body experiment text a scout run's sandbox token reads for `skill_name`, or None.

    None means the caller serves the stored row. Serve a variant only on the row at its `version`.
    """
    run_variant = skill_variant_for_run(team_id=team_id, task_id=task_id, token_id=token_id, skill_name=skill_name)
    if run_variant is None:
        return None
    variant = run_variant.variant
    return ScoutRunSkillVariant(
        name=variant.skill_name,
        version=run_variant.skill_version,
        body=variant.body,
        files=tuple(
            ScoutSkillVariantFile(
                path=file.path,
                content=file.content,
                sha256=file.sha256,
                size=file.size,
                line_count=file.line_count,
                char_count=file.char_count,
            )
            for file in variant.files
        ),
    )


@dataclasses.dataclass(frozen=True)
class SignalSourceTypesState:
    """configured = any bundle row exists; all_enabled = every type is currently enabled."""

    configured: bool
    all_enabled: bool


def signal_source_types_state(
    *, team_id: int, source_product: str, source_types: tuple[str, ...]
) -> SignalSourceTypesState:
    rows = list(
        SignalSourceConfig.objects.filter(
            team_id=team_id,
            source_product=source_product,
            source_type__in=source_types,
        ).values_list("source_type", "enabled")
    )
    enabled_types = {source_type for source_type, enabled in rows if enabled}
    return SignalSourceTypesState(configured=bool(rows), all_enabled=enabled_types == set(source_types))


def set_signal_source_types_enabled(
    *,
    team_id: int,
    source_product: str,
    source_types: tuple[str, ...],
    enabled: bool,
    created_by_id: int,
    config: dict | None = None,
) -> None:
    """Atomically update a product-owned bundle of signal-source types. Every enable refreshes
    ``created_by``. Provided ``config`` keys are merged into each row's stored config rather than
    replacing it, so re-enables can't wipe keys they don't manage (e.g. an operator's ``dry_run``)."""
    with transaction.atomic():
        Team.objects.select_for_update().only("id").get(id=team_id)
        if not enabled:
            disabled = SignalSourceConfig.objects.filter(
                team_id=team_id,
                source_product=source_product,
                source_type__in=source_types,
                enabled=True,
            )
            disabled_rows = list(disabled)
            disabled.update(enabled=False)
            log_source_configs_disabled(disabled_rows)
            return
        for source_type in source_types:
            row, _ = SignalSourceConfig.objects.update_or_create(
                team_id=team_id,
                source_product=source_product,
                source_type=source_type,
                defaults={"enabled": True, "created_by_id": created_by_id},
            )
            if config is not None:
                merged = {**row.config, **config} if isinstance(row.config, dict) else dict(config)
                if merged != row.config:
                    row.config = merged
                    row.save(update_fields=["config"])


def _token_count(text: str) -> int:
    return len(get_tiktoken_encoding_for_model(LLM_TOKEN_COUNT_PROXY_MODEL).encode(text))


def validate_signal_input(
    *,
    source_product: str,
    source_type: str,
    source_id: str,
    description: str,
    weight: float,
    extra: dict | None,
    remediation: SignalRemediation | None,
) -> dict | None:
    """The single emit-time schema check; emitters' tests call it directly so payloads can't drift
    from the contract unnoticed. Raises ``pydantic.ValidationError`` on an unknown type pair or
    mismatched payload; returns the JSON-safe remediation dict ``emit_signal`` forwards."""
    variant_model = SIGNAL_VARIANT_LOOKUP.get((source_product, source_type))
    if variant_model is None:
        raise pydantic.ValidationError.from_exception_data(
            title="SignalInput",
            line_errors=[
                {
                    "type": "value_error",
                    "loc": ("source_product", "source_type"),
                    "input": {"source_product": source_product, "source_type": source_type},
                    "ctx": {"error": ValueError(f"Unknown signal type: {source_product}/{source_type}")},
                }
            ],
        )
    remediation_dict = remediation.model_dump(mode="json", exclude_none=True) if remediation is not None else None
    variant_model.model_validate(
        {
            "source_product": source_product,
            "source_type": source_type,
            "source_id": source_id,
            "description": description,
            "weight": weight,
            "extra": extra or {},
            "remediation": remediation_dict,
        }
    )
    return remediation_dict


def dismiss_report_from_slack(
    team_id: int, report_id: str, *, slack_user_id: str | None = None, user_id: int | None = None
) -> Literal["changed", "unchanged", "refused"]:
    """Facade entrypoint for the Slack 'Dismiss' button. See report_actions.suppress_report_from_slack."""
    from products.signals.backend.report_actions import (
        suppress_report_from_slack,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    return suppress_report_from_slack(team_id, report_id, slack_user_id=slack_user_id, user_id=user_id)


def resolve_report_from_slack(
    team_id: int, report_id: str, *, slack_user_id: str | None = None, user_id: int | None = None
) -> Literal["changed", "unchanged", "refused"]:
    """Facade entrypoint for the Slack 'Mark resolved' button. See report_actions.resolve_report_from_slack."""
    from products.signals.backend.report_actions import (
        resolve_report_from_slack as resolve_report_from_slack_impl,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    return resolve_report_from_slack_impl(team_id, report_id, slack_user_id=slack_user_id, user_id=user_id)


def remove_reviewer_from_slack(
    team_id: int, report_id: str, *, user_id: int
) -> Literal["removed", "not_reviewer", "failed"]:
    """Facade entrypoint for the Slack 'Remove me' button. Takes the member off the report's suggested reviewers."""
    from products.signals.backend.facade.reviewer_exclusions import (  # noqa: PLC0415 — avoids importing the views layer at facade import time
        ReviewerWriteError,
        remove_report_reviewer,
    )

    team = Team.objects.filter(id=team_id).first()
    user = User.objects.filter(id=user_id, is_active=True).first()
    if team is None or user is None:
        return "failed"
    try:
        removed = remove_report_reviewer(
            team=team, report_id=report_id, user=user, scoped_team_ids=None, was_impersonated=False
        )
    except ReviewerWriteError:
        logger.warning("signals_remove_reviewer_from_slack_refused", report_id=report_id, team_id=team_id)
        return "failed"
    except Exception:
        # The removal raises DRF's NotFound for a missing report, which this facade must not import.
        logger.exception("signals_remove_reviewer_from_slack_failed", report_id=report_id, team_id=team_id)
        return "failed"
    return "removed" if removed else "not_reviewer"


def report_slack_thread_pr_notified(
    *, team_id: int, slack_workspace_id: str, channel: str, thread_ts: str, pr_url: str
) -> bool:
    return (
        SignalReportSlackThread.objects.for_team(team_id)
        .filter(
            slack_workspace_id=slack_workspace_id,
            channel=channel,
            thread_ts=thread_ts,
            notified_pr_urls__contains=[pr_url],
        )
        .exists()
    )


def mark_report_slack_thread_pr_notified(
    *, team_id: int, slack_workspace_id: str, channel: str, thread_ts: str, pr_url: str
) -> None:
    SignalReportSlackThread.objects.for_team(team_id).filter(
        slack_workspace_id=slack_workspace_id, channel=channel, thread_ts=thread_ts
    ).exclude(notified_pr_urls__contains=[pr_url]).update(
        notified_pr_urls=Func("notified_pr_urls", Value(pr_url), function="array_append")
    )


def notify_implementation_prs_opened(
    team_id: int, task_id: str, pr_urls: list[str], *, run_id: str | None = None
) -> None:
    from products.signals.backend.implementation_pr_notification_tasks import (  # noqa: PLC0415 - avoids the signals/tasks facade cycle
        deliver_implementation_pr_notifications,
    )
    from products.signals.backend.slack_report_threads import eligible_implementation_pr_urls  # noqa: PLC0415

    try:
        urls = eligible_implementation_pr_urls(team_id=team_id, task_id=task_id, pr_urls=pr_urls)
        if urls:
            transaction.on_commit(
                lambda: deliver_implementation_pr_notifications.delay(
                    team_id=team_id, task_id=task_id, pr_urls=urls, run_id=run_id
                )
            )
    except Exception:
        logger.exception("signals_inbox_pr_notification_failed", team_id=team_id, task_id=task_id)


def notify_implementation_pr_opened(team_id: int, task_id: str, pr_url: str) -> None:
    notify_implementation_prs_opened(team_id, task_id, [pr_url])


def notify_report_slack_thread_created(team_id: int, report_id: str) -> None:
    from products.signals.backend.models import (
        SignalReport,  # noqa: PLC0415 - keeps model imports off the facade import path
    )
    from products.tasks.backend.facade.api import (
        get_pull_requests_for_tasks,  # noqa: PLC0415 - avoids the signals/tasks facade cycle
    )

    try:
        task_ids = [
            run.task_id
            for run in SignalReport.associated_task_runs(
                team_id=team_id, report_id=report_id, product=SIGNALS_PRODUCT, type=TASK_RUN_TYPE_IMPLEMENTATION
            )
        ]
        for task_id, pull_requests in get_pull_requests_for_tasks(team_id, task_ids).items():
            for run_id in dict.fromkeys(pr.run_id for pr in pull_requests):
                notify_implementation_prs_opened(
                    team_id, task_id, [pr.url for pr in pull_requests if pr.run_id == run_id], run_id=run_id
                )
    except Exception:
        logger.exception("signals_inbox_existing_pr_notification_failed", team_id=team_id, report_id=report_id)


def report_id_for_slack_thread(*, team_id: int, slack_workspace_id: str, channel: str, thread_ts: str) -> str | None:
    """Facade entrypoint for the Slack mention handler. See slack_report_threads.report_id_for_slack_thread."""
    from products.signals.backend.slack_report_threads import (
        report_id_for_slack_thread as report_id_for_slack_thread_impl,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    return report_id_for_slack_thread_impl(
        team_id=team_id, slack_workspace_id=slack_workspace_id, channel=channel, thread_ts=thread_ts
    )


def report_team_id_for_slack_thread(
    *, team_ids: Sequence[int], slack_workspace_id: str, channel: str, thread_ts: str
) -> int | None:
    from products.signals.backend.slack_report_threads import (  # noqa: PLC0415 — avoids importing model layer at facade import time
        report_team_id_for_slack_thread as report_team_id_for_slack_thread_impl,
    )

    return report_team_id_for_slack_thread_impl(
        team_ids=team_ids, slack_workspace_id=slack_workspace_id, channel=channel, thread_ts=thread_ts
    )


def record_slack_report_discussion(
    *, team_id: int, report_id: str, task_id: str, user_id: int, question: str | None = None
) -> None:
    """Record a discussion started by a verified Slack user after its thread mapping is saved.

    `question` is kept on the action row rather than read back from the task, because a `task:write`
    credential can rewrite the task's description. `report_discussions` returns it to the report's scout.
    """
    from products.signals.backend.models import SignalReport, SignalReportAction
    from products.signals.backend.task_run_artefacts import record_report_task

    SignalReport.objects.get(team_id=team_id, id=report_id)
    record_report_task(team_id=team_id, report_id=report_id, task_id=task_id, relationship=TASK_RUN_TYPE_DISCUSSION)
    SignalReportAction.record(
        team_id=team_id,
        report_id=report_id,
        user_id=user_id,
        action_type=SignalReportAction.ActionType.SLACK_DISCUSSION,
        metadata={"task_id": task_id, "question": question} if question else None,
    )


def persisted_repo_selection(report_id: str) -> "RepoSelectionResult | None":
    """Facade entrypoint for a report's latest repo selection. See select_repo.persisted_repo_selection."""
    from products.signals.backend.report_generation.select_repo import (
        persisted_repo_selection as persisted_repo_selection_impl,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    return persisted_repo_selection_impl(report_id)


def saved_repository_connected(team_id: int, repository: str) -> bool:
    """Facade entrypoint for checking whether a saved repository is still connected."""
    from products.signals.backend.report_generation.select_repo import (
        saved_repository_connected as saved_repository_connected_impl,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    return saved_repository_connected_impl(team_id, repository)


def capture_saved_repository_unreachable(
    *, team_id: int, repository: str, path: str, report_id: str | None = None
) -> None:
    """Facade entrypoint for capturing an unreachable saved repository event."""
    from products.signals.backend.report_generation.select_repo import (
        capture_saved_repository_unreachable as capture_impl,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    capture_impl(team_id=team_id, repository=repository, path=path, report_id=report_id)


def autostart_base_branch_for_repository(team_id: int, repository: str | None) -> str | None:
    """Team's configured base branch for ``repository``, for callers outside the signals product."""
    if not repository:
        return None

    from products.signals.backend.models import (
        SignalTeamConfig,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    config = SignalTeamConfig.objects.filter(team_id=team_id).only("autostart_base_branches").first()
    return config.base_branch_for(repository) if config is not None else None


def get_default_slack_notification_channel(team_id: int) -> str | None:
    """Team-default Slack channel for signal notifications, stored as "<channel_id>|#name"."""
    from products.signals.backend.models import (
        SignalTeamConfig,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    config = SignalTeamConfig.objects.filter(team_id=team_id).only("default_slack_notification_channel").first()
    if config is None:
        return None
    value = (config.default_slack_notification_channel or "").strip()
    return value or None


def get_default_slack_notification_integration_id(team_id: int) -> int | None:
    """The Slack integration that owns the team-default channel.

    None for an unbound legacy channel, and for a binding to a workspace that is no longer connected.
    """
    from products.signals.backend.models import (
        SignalTeamConfig,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    bound_id = (
        SignalTeamConfig.objects.filter(team_id=team_id)
        .values_list("default_slack_notification_integration_id", flat=True)
        .first()
    )
    if bound_id is None or not IntegrationManager.slack.any.get_many(team_id, [bound_id]):
        return None
    return bound_id


def set_default_slack_notification_channel(team_id: int, value: str | None, *, integration_id: int | None) -> None:
    """Idempotently set the team-default Slack channel for signal notifications, and the workspace that owns it."""
    from products.signals.backend.models import (
        SignalTeamConfig,  # noqa: PLC0415 — avoids importing model layer at facade import time
    )

    SignalTeamConfig.objects.update_or_create(
        team_id=team_id,
        defaults={
            "default_slack_notification_channel": value or None,
            "default_slack_notification_integration_id": integration_id if value else None,
        },
    )


# ---------------------------------------------------------------------------
# Slack onboarding: the signal sources offered in the inbox onboarding flow.
# One catalog drives the list, the toggles, and the "connected" checks.
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class OnboardingSource:
    """A signal source shown in the Slack onboarding flow, with current state."""

    key: str
    label: str
    description: str
    enabled: bool
    # False for a source that authorizes itself elsewhere: onboarding reports it instead of
    # offering a checkbox that would have nothing to write.
    togglable: bool = True


def _has_emitting_replay_scanner(team_id: int) -> bool:
    from products.replay_vision.backend.facade.api import (
        has_signal_emitting_scanner,  # noqa: PLC0415 — keeps the Replay Vision stack off this import path
    )

    return has_signal_emitting_scanner(team_id)


@dataclasses.dataclass(frozen=True)
class _SourceSpec:
    key: str
    label: str
    description: str
    # The SignalSourceConfig (source_product, source_type) rows ticking this source enables.
    # Empty when the source authorizes itself elsewhere, which is also what makes it untickable.
    pairs: tuple[tuple[str, str], ...] = ()
    # Reads the on/off state of a source that has no config row to read it from.
    enabled_check: Callable[[int], bool] | None = None


_SOURCE_CATALOG: tuple[_SourceSpec, ...] = (
    _SourceSpec(
        "error_tracking",
        "Error tracking",
        "new, reopened & spiking issues",
        (
            ("error_tracking", "issue_created"),
            ("error_tracking", "issue_reopened"),
            ("error_tracking", "issue_spiking"),
        ),
    ),
    _SourceSpec(
        "replay_vision",
        "Replay vision",
        "bugs and UX problems scanners find in recordings",
        enabled_check=_has_emitting_replay_scanner,
    ),
)
_SOURCE_BY_KEY: dict[str, _SourceSpec] = {spec.key: spec for spec in _SOURCE_CATALOG}


# The two statuses a reader still has something to do about, and the only two that stamp
# `first_visible_at`. An allowlist rather than a denylist, so a status added later is not silently
# offered to a first-time user.
_OFFERABLE_STATUSES = (SignalReport.Status.READY, SignalReport.Status.PENDING_INPUT)


@frozen
class InboxReportSummary:
    """One report, named well enough for an agent to offer it by id."""

    report_id: str
    title: str


@frozen
class WaitingReports:
    """What a team has waiting in its inbox: how many, and the newest few that can be named.

    `offerable` is shorter than `count` whenever more are waiting than the caller asked for, or one
    has no title yet. That is expected, not a mismatch — see `waiting_reports`.
    """

    count: int
    offerable: tuple[InboxReportSummary, ...]


_REPORT_TITLE_LIMIT = 120


def waiting_reports(team_id: int, limit: int = 3) -> WaitingReports:
    """What is waiting in the team's inbox, newest named first.

    One eligibility rule for both halves, because they drifted apart when there were two:
    `first_visible_at` is stamped once on the first transition into ready or pending_input and never
    cleared, so the status filter is the only thing keeping a resolved, archived or re-running report
    from reading as one that is waiting.

    The two halves then differ on titles, deliberately. `count` is what the inbox will show them, and
    the inbox renders a titleless report from its summary, so it counts. `offerable` has to name a
    report in a sentence, so a titleless one is skipped rather than offered as a blank row.
    """
    waiting = SignalReport.objects.filter(
        team_id=team_id, first_visible_at__isnull=False, status__in=_OFFERABLE_STATUSES
    )
    newest_named = (
        waiting.exclude(title__isnull=True)
        .exclude(title="")
        .order_by("-first_visible_at")
        .values_list("id", "title")[:limit]
    )
    return WaitingReports(
        count=waiting.count(),
        offerable=tuple(
            InboxReportSummary(report_id=str(report_id), title=" ".join((title or "").split())[:_REPORT_TITLE_LIMIT])
            for report_id, title in newest_named
        ),
    )


def _enabled_source_configs() -> QuerySet[SignalSourceConfig]:
    return (
        SignalSourceConfig.objects.filter(enabled=True)
        # Retired: rows outlive the feature until the cleanup migration runs, and counting one marks
        # onboarding complete on a source that emits nothing.
        .exclude(source_product="session_replay", source_type="session_analysis_cluster")
    )


def has_enabled_source(team_id: int) -> bool:
    """True once the team has at least one enabled signal source — i.e. there's something to respond to.

    Replay Vision is checked separately because it has no config row to find: each scanner's own
    `emits_signals` flag authorizes it (see `SignalSourceConfig.is_source_enabled`)."""
    if _enabled_source_configs().filter(team_id=team_id).exists():
        return True
    return _has_emitting_replay_scanner(team_id)


def team_ids_with_enabled_source() -> set[int]:
    """Every team that `has_enabled_source` is true for, in two queries."""
    from products.replay_vision.backend.facade.api import (
        team_ids_with_signal_emitting_scanner,  # noqa: PLC0415 — keeps the Replay Vision stack off this import path
    )

    with_config = set(_enabled_source_configs().values_list("team_id", flat=True))
    return with_config | team_ids_with_signal_emitting_scanner()


def organization_acted_on_report(organization_id: "str | uuid.UUID") -> bool:
    """True once someone in the org has acted on a Self-driving report — resolved or dismissed one.

    Growth's product push reads this to stop advertising Self-driving to an org that already
    engages with it, and to close an active Self-driving campaign as adopted.
    """
    return SignalReport.objects.filter(
        team__organization_id=organization_id,
        status__in=[
            SignalReport.Status.RESOLVED,
            SignalReport.Status.MONITORING,
            SignalReport.Status.CLOSED,
            SignalReport.Status.SUPPRESSED,
        ],
    ).exists()


def team_ids_with_source_product_enabled(source_product: str) -> list[int]:
    """Team ids with at least one enabled source of ``source_product`` — the enrolment list a
    product's own scheduled emitter fans out over (e.g. engineering_analytics' CI-signals
    coordinator). Per-``source_type`` and org AI-approval gating still happens in ``emit_signal``;
    this is the cheap pre-filter so a sweep skips teams that never turned the product on."""
    return list(
        SignalSourceConfig.objects.filter(source_product=source_product, enabled=True)
        .values_list("team_id", flat=True)
        .distinct()
    )


def is_signal_source_enabled(team_id: int, source_product: str, source_type: str) -> bool:
    """Whether ``emit_signal`` will accept this ``(source_product, source_type)`` for the team, or
    silently drop it. A scheduled emitter that pre-checks this can skip a disabled type instead of
    recording a phantom emission in its own dedupe ledger — ``emit_signal`` returns silently, not by
    raising, so the caller can't otherwise tell an accepted emit from a dropped one."""
    return SignalSourceConfig.is_source_enabled(team_id, source_product, source_type)


def onboarding_sources(team_id: int) -> list[OnboardingSource]:
    """The onboarding sources, in order, with current enabled state (for pre-checking the checkboxes)."""
    enabled_pairs = set(
        SignalSourceConfig.objects.filter(team_id=team_id, enabled=True).values_list("source_product", "source_type")
    )
    return [
        OnboardingSource(
            key=spec.key,
            label=spec.label,
            description=spec.description,
            enabled=(
                spec.enabled_check(team_id) if spec.enabled_check else any(pair in enabled_pairs for pair in spec.pairs)
            ),
            togglable=bool(spec.pairs),
        )
        for spec in _SOURCE_CATALOG
    ]


def set_sources(team_id: int, user_id: int | None, selected_keys: list[str]) -> None:
    """Sync the team's onboarding sources to ``selected_keys`` (tick = enable, untick = disable;
    enabling a source sets up its SignalSourceConfig)."""
    selected = set(selected_keys)
    for spec in _SOURCE_CATALOG:
        if not spec.pairs:
            # Authorized elsewhere (Replay Vision, per scanner), so onboarding never offered it as a
            # checkbox and has nothing to write here.
            continue
        want_on = spec.key in selected
        for source_product, source_type in spec.pairs:
            if want_on:
                defaults: dict = {"enabled": True, "created_by_id": user_id}
                obj, created = SignalSourceConfig.objects.get_or_create(
                    team_id=team_id, source_product=source_product, source_type=source_type, defaults=defaults
                )
                if not created and not obj.enabled:
                    obj.enabled = True
                    obj.save(update_fields=["enabled", "updated_at"])
            else:
                disabled = SignalSourceConfig.objects.filter(
                    team_id=team_id, source_product=source_product, source_type=source_type, enabled=True
                )
                disabled_rows = list(disabled)
                disabled.update(enabled=False)
                log_source_configs_disabled(disabled_rows)


# Each source carries two names: the label, which is the product it comes from, and the watch, which
# is the problem it catches. Onboarding copy needs the second one, because "error tracking" tells a
# first-time reader nothing about what turning it on did for them.
_ONBOARDING_NATIVE_SOURCES: tuple[tuple[str, tuple[str, ...], str, str], ...] = (
    (
        SignalSourceProduct.ERROR_TRACKING,
        ("issue_created", "issue_reopened", "issue_spiking"),
        "error tracking",
        "errors",
    ),
    (SignalSourceProduct.HEALTH_CHECKS, ("health_issue",), "health checks", "failing health checks"),
    (SignalSourceProduct.CONVERSATIONS, ("ticket",), "support tickets", "support tickets"),
    (SignalSourceProduct.LLM_ANALYTICS, ("evaluation_report",), "AI observability", "AI evals"),
    (SignalSourceProduct.ANALYTICS, ("anomaly_investigation",), "product analytics", "metric swings"),
)


_ONBOARDING_LABELS: dict[str, str] = {product: label for product, _, label, _watch in _ONBOARDING_NATIVE_SOURCES}


@dataclasses.dataclass(frozen=True)
class OnboardingSources:
    labels: tuple[str, ...]
    watches: tuple[str, ...]
    newly_enabled: bool


def _active_source_labels(team_id: int) -> tuple[str, ...]:
    products = (
        SignalSourceConfig.objects.filter(team_id=team_id, enabled=True)
        .values_list("source_product", flat=True)
        .distinct()
    )
    labels = {
        _ONBOARDING_LABELS.get(product) or SIGNAL_SOURCE_PRODUCT_LABELS.get(SignalSourceProduct(product), product)
        for product in products
    }
    return tuple(sorted(labels))


def enable_onboarding_signal_sources(team_id: int, user_id: int) -> OnboardingSources:
    known = set(SignalSourceConfig.objects.filter(team_id=team_id).values_list("source_product", "source_type"))
    created: list[str] = []
    watches: list[str] = []
    for source_product, source_types, label, watch in _ONBOARDING_NATIVE_SOURCES:
        missing = tuple(t for t in source_types if (source_product, t) not in known)
        if not missing:
            continue
        try:
            set_signal_source_types_enabled(
                team_id=team_id,
                source_product=source_product,
                source_types=missing,
                enabled=True,
                created_by_id=user_id,
            )
        except Exception:
            logger.exception("onboarding_signal_source_enable_failed", team_id=team_id, source_product=source_product)
            continue
        created.append(label)
        watches.append(watch)
    if created:
        return OnboardingSources(labels=tuple(created), watches=tuple(watches), newly_enabled=True)
    return OnboardingSources(labels=_active_source_labels(team_id), watches=(), newly_enabled=False)


# The signal channel's generic `extra` passthrough only forwards top-level *scalar* values,
# each truncated — never nested lists/dicts. Source `extra` payloads nest *uncurated*
# customer-derived content (pganalyze `references[].queryText` raw SQL, session-replay
# `event_history`, scout `evidence` summaries) that we don't want to forward wholesale; scalars
# are the cheap-to-query attribution we actually want (`scout_run_id`, `task_run_id`,
# `skill_name`, …). The cap bounds top-level strings that could still be large (e.g. an
# `error_message`). This governs only the opaque `extra` blob — it is NOT a blanket ban on
# report substance in telemetry. The report channel deliberately forwards specific, curated,
# scout-authored fields (title / summary) on its own lifecycle events, where the content *is*
# the product output rather than an arbitrary nested blob; see `scout_harness/tools/report.py`.
_MAX_TELEMETRY_STR_LEN = 256

# Keys that contain identity or customer-authored content rather than attributes of a signal. A source
# may carry one on `extra` because triage needs it, but lifecycle events do not, so the scalar
# passthrough drops it.
_TELEMETRY_EXCLUDED_EXTRA_KEYS = frozenset({"author_login", "value"})


def _telemetry_props_from_extra(extra: dict | None) -> dict:
    if not extra:
        return {}
    props: dict = {}
    for key, value in extra.items():
        if key in _TELEMETRY_EXCLUDED_EXTRA_KEYS:
            continue
        if isinstance(value, str):
            props[key] = value[:_MAX_TELEMETRY_STR_LEN]
        elif isinstance(value, (bool, int, float)):
            props[key] = value
    return props


async def emit_signal(
    team: Team,
    source_product: str,
    source_type: str,
    source_id: str,
    description: str,
    weight: float = 0.5,
    extra: dict | None = None,
    remediation: SignalRemediation | None = None,
    idempotency_key: str | None = None,
    signal_id: str | None = None,
    sync_with_source: bool = False,
    source_match_signal_id: str | None = None,
    source_match_report_id: str | None = None,
    observed_at: datetime | None = None,
) -> bool:
    """
    Emit a signal for grouping and potential report generation, fire-and-forget.

    Returns True when the signal was dispatched to the pipeline, and False when it was skipped: the
    organization has not approved AI data processing, the source is off, the signal is already
    finalized, the team's steering filtered it, or its idempotency key was already used.

    Active path:
        emit_signal() -> SignalEmitterWorkflow -> BufferSignalsWorkflow -> TeamSignalGroupingV2Workflow

    A source in `DIRECT_STEERABLE_SOURCES` is checked against the team's steering first and dropped
    when the team's rules say to skip it (see `emission/direct_gate.py`). A team that wrote no
    steering is unaffected. Sources that reach here through the batch pipeline already ran their own
    steered gate, so they stay out of that set and are never judged twice.

    Args:
        team: The team object
        source_product: Product emitting the signal (e.g., "experiments", "web_analytics")
        source_type: Type of signal (e.g., "significance_reached", "traffic_anomaly")
        source_id: Unique identifier within the source (e.g., experiment UUID)
        description: Human-readable description that will be embedded
        weight: Importance/confidence of signal (0.0-1.0). Weight of 1.0 triggers summary.
        extra: Optional product-specific metadata. Its top-level scalar values (truncated) are
            flattened onto the `signal_emission_started` and `signal_emitted` analytics events
            alongside the core `source_*` keys (which win on conflict) — see
            `_telemetry_props_from_extra` — so per-source attribution (e.g. the scout harness's
            `scout_run_id` / `skill_name`) is queryable downstream without a schema change.
            Nested lists/dicts are never forwarded.
        remediation: Optional fix guidance (separate from extra), validated against the
            `SignalRemediation` schema and capped at MAX_SIGNAL_REMEDIATION_TOKENS tokens
            (`human` + `agent` combined). When set, the signal is treated as actionable: the guidance
            is surfaced to the research agent as authoritative direction, which it follows instead of
            investigating from scratch. Not required by any existing source.
        idempotency_key: Optional stable key for callers that may retry. Repeated calls with
            the same key, source product, and source type start at most one emitter workflow.
        sync_with_source: Route a new material version of the same source record back to its
            existing report instead of relying on semantic matching.
        source_match_signal_id: Existing signal matched by durable source identity, when known.
        source_match_report_id: Existing report matched by durable source identity, when known.

    Example:
        await emit_signal(
            team=team,
            source_product="github",
            source_type="issue",
            source_id="posthog/posthog#12345",
            description="GitHub Issue #12345: Button doesn't work on Safari\nLabels: bug\n...",
            weight=0.8,
            extra={"html_url": "https://github.com/posthog/posthog/issues/12345", "number": 12345, ...},
        )
    """
    if idempotency_key is not None and not idempotency_key.strip():
        raise ValueError("idempotency_key must not be empty")

    # Deferred: the temporal package imports the facade back (reingestion -> emit_signal), so
    # importing these workflows at module scope forms a circular import and drags the whole
    # temporal stack onto the Django startup path. Resolved lazily at call time instead.
    from products.signals.backend.temporal.buffer import BufferSignalsWorkflow  # noqa: PLC0415
    from products.signals.backend.temporal.emitter import SignalEmitterInput, SignalEmitterWorkflow  # noqa: PLC0415
    from products.signals.backend.temporal.types import BufferSignalsInput, EmitSignalInputs  # noqa: PLC0415

    organization = await database_sync_to_async(lambda: team.organization)()
    if not organization.is_ai_data_processing_approved:
        if signal_id:
            await database_sync_to_async(complete_signal_pipeline)(
                team_id=team.id, signal_id=signal_id, billing_exempt=system_source_exempt(source_product)
            )
        return False

    is_enabled = await database_sync_to_async(SignalSourceConfig.is_source_enabled, thread_sensitive=False)(
        team.id, source_product, source_type
    )
    if observed_at is not None and timezone.is_naive(observed_at):
        observed_at = observed_at.replace(tzinfo=UTC)
    stale_before_activation = False
    if is_enabled and observed_at is not None and observed_at <= timezone.now() - SIGNAL_BACKLOG_WINDOW:
        from products.signals.backend.github_disconnect import predates_signal_activation  # noqa: PLC0415

        stale_before_activation = await database_sync_to_async(predates_signal_activation)(team, observed_at)
    if not is_enabled or stale_before_activation:
        if signal_id:
            await database_sync_to_async(complete_signal_pipeline)(
                team_id=team.id, signal_id=signal_id, billing_exempt=system_source_exempt(source_product)
            )
        return False

    description_tokens = _token_count(description)
    if description_tokens > MAX_SIGNAL_DESCRIPTION_TOKENS:
        raise ValueError(
            f"Signal description exceeds {MAX_SIGNAL_DESCRIPTION_TOKENS} tokens ({description_tokens} tokens). "
            f"Truncate the description before calling emit_signal."
        )

    if remediation is not None:
        remediation_tokens = _token_count(f"{remediation.human}\n{remediation.agent}")
        if remediation_tokens > MAX_SIGNAL_REMEDIATION_TOKENS:
            raise ValueError(
                f"Signal remediation exceeds {MAX_SIGNAL_REMEDIATION_TOKENS} tokens ({remediation_tokens} tokens). "
                f"Trim the remediation guidance before calling emit_signal."
            )

    remediation_dict = validate_signal_input(
        source_product=source_product,
        source_type=source_type,
        source_id=source_id,
        description=description,
        weight=weight,
        extra=extra,
        remediation=remediation,
    )

    # Fire a "started" marker so direct callers (error tracking, AI observability evals, etc.)
    # that don't go through the data-source pipeline still have a top-of-funnel event. The gap to
    # `signal_emitted` surfaces Temporal/dispatch failures, once the steering gate below is
    # subtracted: started - signal_data_source_filtered - emitted = failures.
    def capture_emission_event(event: str, properties: dict[str, Any] | None = None) -> None:
        try:
            posthoganalytics.capture(
                event=event,
                distinct_id=str(team.uuid),
                properties={
                    **_telemetry_props_from_extra(extra),
                    "source_product": source_product,
                    "source_type": source_type,
                    "source_id": source_id,
                    **(properties or {}),
                },
                groups=groups(organization, team),
            )
        except Exception:
            # Swallow the exception, to avoid breaking the flow over failed analytics event
            logger.exception(
                f"Failed to capture {event} event",
                source_product=source_product,
                source_type=source_type,
                source_id=source_id,
            )

    capture_emission_event("signal_emission_started")

    signal_id = signal_id or signal_id_for(
        team_id=team.id, source_product=source_product, source_type=source_type, idempotency_key=idempotency_key
    )
    if await database_sync_to_async(finalized_signal_ids)(team_id=team.id, signal_ids=[signal_id]):
        return False

    try:
        await database_sync_to_async_pool(admit_signal)(
            team=team, signal_id=signal_id, billing_exempt=system_source_exempt(source_product)
        )
    except (QuotaLimitExceeded, TrialRefused) as error:
        reason = error.reason if isinstance(error, TrialRefused) else "quota_limited"
        capture_emission_event("signal_data_source_filtered", {"filter_reason": reason})
        return False

    # Below the started event on purpose: a filtered signal then has a top-of-funnel event to be
    # counted against, so a steering drop reads apart from a dispatch failure rather than as one.
    if (source_product, source_type) in DIRECT_STEERABLE_SOURCES:
        # Deferred: the emission package imports this facade back, and its __init__ registers every
        # emitter, which must stay off the import path of Celery workers and management commands.
        from products.signals.backend.emission.direct_gate import steering_filters_signal  # noqa: PLC0415

        if await steering_filters_signal(
            signal_id=signal_id,
            team=team,
            organization=organization,
            source_product=source_product,
            source_type=source_type,
            source_id=source_id,
            description=description,
            weight=weight,
            extra=extra or {},
        ):
            await database_sync_to_async(complete_signal_pipeline, thread_sensitive=False)(
                team_id=team.id, signal_id=signal_id, billing_exempt=system_source_exempt(source_product)
            )
            return False

    client = await async_connect()

    signal_input = EmitSignalInputs(
        signal_id=signal_id,
        team_id=team.id,
        source_product=source_product,
        source_type=source_type,
        source_id=source_id,
        description=description,
        weight=weight,
        extra=extra or {},
        remediation=remediation_dict,
        sync_with_source=sync_with_source,
        source_match_signal_id=source_match_signal_id,
        source_match_report_id=source_match_report_id,
        observed_at=(observed_at or timezone.now()).isoformat(),
    )

    # Ensure the buffer workflow is running (idempotent)
    try:
        await client.start_workflow(
            BufferSignalsWorkflow.run,
            BufferSignalsInput(team_id=team.id),
            id=BufferSignalsWorkflow.workflow_id_for(team.id),
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            run_timeout=timedelta(hours=1),
        )
    except temporalio.exceptions.WorkflowAlreadyStartedError:
        pass

    # Fire-and-forget: the emitter workflow will submit the signal to the buffer
    # via update, blocking if the buffer is full (backpressure).
    emitter_idempotency_key = (
        f"{source_product}:{source_type}:{idempotency_key}" if idempotency_key is not None else None
    )
    try:
        await client.start_workflow(
            SignalEmitterWorkflow.run,
            SignalEmitterInput(team_id=team.id, signal=signal_input),
            id=SignalEmitterWorkflow.workflow_id_for(team.id, emitter_idempotency_key),
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            run_timeout=timedelta(minutes=10),
            id_reuse_policy=(
                WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY
                if emitter_idempotency_key is not None
                else WorkflowIDReusePolicy.ALLOW_DUPLICATE
            ),
        )
    except temporalio.exceptions.WorkflowAlreadyStartedError:
        if emitter_idempotency_key is None:
            raise
        # A repeated idempotency key is a deliberate dedupe, so label it rather than leave it to
        # read as a dispatch failure in started - filtered - emitted.
        capture_emission_event("signal_data_source_filtered", {"filter_reason": "duplicate_emission"})
        return False

    # Fire the analytics event only after the signal is definitively queued so
    # Temporal/connection failures don't inflate the "signals emitted" metric.
    capture_emission_event("signal_emitted")
    return True


def forward_report_discussion_note(
    *,
    team: Team,
    report_id: str | None,
    relationship: str | None,
    text: str,
    question: str | None,
    user_id: int | None,
    scoped_team_ids: Sequence[int] | None,
    api_scopes: Sequence[str] | None,
) -> str | None:
    """Forward an inbox "Discuss" question to the report's scout as a steering note.

    Called by the tasks presentation layer once a discussion task exists, with the calling
    credential's reach (`scoped_team_ids`, `api_scopes`) read off the request there — the note write
    is gated on authorization the task creation itself doesn't require. Only a `discussion`
    relationship forwards, so an implementation or research kickoff never leaves a note. Best-effort:
    returns the note id, or None when nothing was forwarded.
    """
    from products.signals.backend.discussion_notes import (  # noqa: PLC0415 — keeps the notes stack off this module's import path
        forward_discussion_note,
    )

    if relationship != TASK_RUN_TYPE_DISCUSSION or not report_id:
        return None

    return forward_discussion_note(
        team=team,
        report_id=report_id,
        text=text,
        question=question,
        user_id=user_id,
        scoped_team_ids=scoped_team_ids,
        api_scopes=api_scopes,
    )


@dataclasses.dataclass(frozen=True)
class SignalSourceSliceOutcomes:
    """What one source slice's signals led to: reports they were grouped into and the PRs off those."""

    signal_count: int
    report_count: int
    pr_count: int
    merged_pr_count: int
    # Newest first, so a caller can link to what the counts are counting.
    reports: "list[SignalSourceSliceReport]"
    pull_requests: "list[SignalSourceSlicePullRequest]"


@frozen
class SignalSourceSlicePullRequest:
    """One implementation PR opened on a report the slice's signals were grouped into."""

    url: str
    merged: bool


@frozen
class SignalSourceSliceReport:
    """One inbox report a source slice's signals were grouped into."""

    id: str
    title: str | None
    status: str
    created_at: datetime


def _live_reports_for_signal_source_slice(
    team: Team, *, source_product: str, source_type: str, extra_equals: dict[str, str]
) -> tuple[SourceSliceSignalStats, list[SignalSourceSliceReport]]:
    """The slice's signal stats, plus its reports newest first.

    CH metadata is not authoritative, so only report ids that parse and still exist for this team
    survive.
    """
    stats = fetch_signal_stats_for_source_slice(
        team, source_product=source_product, source_type=source_type, extra_equals=extra_equals
    )
    candidate_ids = []
    for report_id in stats.report_ids:
        try:
            candidate_ids.append(uuid.UUID(report_id))
        except ValueError:
            continue
    if not candidate_ids:
        return stats, []
    reports = [
        SignalSourceSliceReport(
            id=str(row["id"]), title=row["title"], status=row["status"], created_at=row["created_at"]
        )
        for row in SignalReport.objects.filter(team=team, id__in=candidate_ids)
        .exclude(status=SignalReport.Status.DELETED)
        .order_by("-created_at")
        .values("id", "title", "status", "created_at")
    ]
    return stats, reports


def get_outcomes_for_signal_source_slice(
    *, team: Team, source_product: str, source_type: str, extra_equals: dict[str, str]
) -> SignalSourceSliceOutcomes:
    """Aggregate downstream outcomes for signals of `(source_product, source_type)` narrowed by
    equality on `extra` keys (e.g. Replay Vision's `scanner_id`).

    Reports are counted only if the row still exists for this team and is not soft-deleted; a
    report usually aggregates signals from several sources, so these are contributions, not sole
    causes. PR counts include all linked implementation PRs, deduplicated by URL because several
    reports can share a PR.
    """
    from products.signals.backend.implementation_pr import (  # noqa: PLC0415 — keeps the tasks facade off this module's import path
        fetch_implementation_prs_for_reports,
    )

    stats, reports = _live_reports_for_signal_source_slice(
        team, source_product=source_product, source_type=source_type, extra_equals=extra_equals
    )
    report_ids = [report.id for report in reports]
    prs = fetch_implementation_prs_for_reports(report_ids, team_id=team.id)
    # Reports arrive newest first, so the first sighting of a URL keeps that order; several reports can share a PR.
    pull_requests: dict[str, SignalSourceSlicePullRequest] = {}
    for report_id in report_ids:
        for pr in prs.get(report_id, []):
            known = pull_requests.get(pr.url)
            pull_requests[pr.url] = SignalSourceSlicePullRequest(
                url=pr.url, merged=pr.merged or bool(known and known.merged)
            )
    return SignalSourceSliceOutcomes(
        signal_count=stats.signal_count,
        report_count=len(report_ids),
        pr_count=len(pull_requests),
        merged_pr_count=sum(1 for pr in pull_requests.values() if pr.merged),
        reports=reports,
        pull_requests=list(pull_requests.values()),
    )


def get_reports_for_signal_source_slice(
    *, team: Team, source_product: str, source_type: str, extra_equals: dict[str, str]
) -> list[SignalSourceSliceReport]:
    """The same slice as `get_outcomes_for_signal_source_slice`, hydrated instead of counted, newest first.

    Grouping runs after the emitting caller returns, so an empty list means "not grouped yet" as
    much as "never grouped".
    """
    _, reports = _live_reports_for_signal_source_slice(
        team, source_product=source_product, source_type=source_type, extra_equals=extra_equals
    )
    return reports


@frozen
class ScoutCreated:
    """What a scout creation produced. `created` is False when a scout of that name already existed
    and the supplied config was applied to it instead."""

    skill: Any
    config: Any
    created: bool


def create_scout_for_source(
    *,
    team: "Team",
    user: Any,
    name: str | None = None,
    display_name: str = "",
    description: str,
    body: str,
    files: list[Any],
    config_options: dict[str, Any],
    request: Any,
    serializer_context: dict[str, Any],
    source_product: str,
    source_id: str,
) -> "ScoutCreated":
    """Create a scout owned by one of another product's objects, recording `(source_product,
    source_id)` on its config.

    The caller must already have checked that the requesting user may act on the object it names —
    the pair is not settable through the public scout API precisely because Signals cannot make that
    check for an object it knows nothing about. Imported here rather than defined here because the
    creation flow lives with the private helpers it shares with the scout create endpoint.

    With no `name`, the slug is derived from `display_name` the way the public endpoint derives it.
    """
    # Imported inside the call to keep the view module (and the whole API surface it imports) off the
    # facade's import path, which Celery workers and management commands also load.
    from products.signals.backend.scout_harness.views import (  # noqa: PLC0415 — keeps the API surface off the import path
        create_scout_for_source as _create,
        create_scout_with_generated_slug,
    )

    if name:
        outcome = _create(
            team=team,
            user=user,
            name=name,
            display_name=display_name,
            description=description,
            body=body,
            files=files,
            config_options=config_options,
            request=request,
            serializer_context=serializer_context,
            source_product=source_product,
            source_id=source_id,
        )
    else:
        outcome = create_scout_with_generated_slug(
            team=team,
            user=user,
            display_name=display_name,
            description=description,
            body=body,
            files=files,
            config_options=config_options,
            request=request,
            serializer_context=serializer_context,
            source_product=source_product,
            source_id=source_id,
        )
    return ScoutCreated(skill=outcome.skill, config=outcome.config, created=outcome.created)


@frozen
class ScoutReport:
    """A report a scout filed, with the run that filed it. `filed_at` is that run's start, which is
    what a reader means by when the report landed; the report row's own timestamps move on later edits."""

    report_id: str
    skill_name: str
    filed_at: datetime
    title: str
    summary: str
    # Charts the scout attached, in the stored `{chart_id, title, query, caption?, size?}` shape. The
    # summary places one inline with a `[label](chart:<chart_id>)` link.
    charts: list[dict[str, Any]]


def scout_reports_for_source(
    team_id: int,
    source_product: str,
    source_id: str,
    *,
    report_id: str | None = None,
    limit: int = 50,
) -> list[ScoutReport]:
    """Reports filed by the scouts another product stood up for one of its objects, newest first.

    `(source_product, source_id)` is recorded on the config at creation and is not user-editable, so
    this doubles as the ownership check: a report filed by a scout belonging to something else is not
    returned, which lets a caller answer "is this report mine to show?" without reading scout tables.
    """
    skill_names = list(
        SignalScoutConfig.objects.for_team(team_id)
        .filter(source_product=source_product, source_id=source_id)
        .values_list("skill_name", flat=True)
    )
    if not skill_names:
        return []

    # Authorship only, never `edited_report_ids`: `edit_report` resolves its target by team alone, so
    # a scout can edit a report it did not write. Treating an edit as ownership would expose any
    # report one of these scouts happened to touch to a caller who only has access to this source.
    runs = (
        SignalScoutRun.objects.for_team(team_id)
        .filter(skill_name__in=skill_names)
        # A run that filed nothing cannot contribute a report, and a scout that runs often but files
        # rarely would otherwise stream its whole history through here to return a short list. With
        # empty runs excluded, `limit` rows is always enough, so Postgres stops rather than Python.
        .exclude(emitted_report_ids=[])
        .exclude(emitted_report_ids__isnull=True)
        .order_by("-created_at")
    )
    if report_id is not None:
        # Index-backed by `signal_scout_run_emitted_idx`, so a single report read does not walk the
        # team's run history.
        # `@>` served by `signal_scout_run_emitted_idx`. Exactly one run emits a given report, so
        # one row is all there is to find.
        runs = runs.filter(emitted_report_ids__contains=[report_id])[:1]

    filed: dict[str, tuple[str, datetime]] = {}
    if report_id is None:
        runs = runs[:limit]
    for skill_name, created_at, emitted_ids in runs.values_list(
        "skill_name", "created_at", "emitted_report_ids"
    ).iterator():
        for candidate in emitted_ids or []:
            # A report is emitted by exactly one run, so this run is the one that filed it.
            if candidate not in filed:
                filed[candidate] = (skill_name, created_at)
        if report_id is not None:
            if report_id in filed:
                break
        elif len(filed) >= limit:
            break

    wanted = [report_id] if report_id is not None else list(filed)[:limit]
    # A deleted or suppressed report is one the platform decided not to show; surfacing it here
    # would route around that decision.
    rows = SignalReport.objects.filter(team_id=team_id, id__in=[w for w in wanted if w in filed]).exclude(
        status__in=[SignalReport.Status.DELETED, SignalReport.Status.SUPPRESSED]
    )
    by_id = {str(row.id): row for row in rows}
    reports: list[ScoutReport] = []
    for candidate in wanted:
        row = by_id.get(candidate)
        if row is None:
            continue
        skill_name, created_at = filed[candidate]
        reports.append(
            ScoutReport(
                report_id=candidate,
                skill_name=skill_name,
                filed_at=created_at,
                title=row.title or "",
                summary=row.summary or "",
                charts=row.charts or [],
            )
        )
    return reports


def update_scout_for_source(
    team_id: int,
    source_product: str,
    config_id: str,
    *,
    enabled: bool | None = None,
    run_cron_schedule: str | None = None,
    output_destinations: dict[str, Any] | None = None,
) -> bool:
    """Apply the schedule/enablement/delivery updates a source product may make to its own scout.

    Returns False when no scout with that config id belongs to the source. The skill body is
    deliberately not updatable here — prompt edits go through the scout surface, where the
    skill-authoring bar applies.
    """
    config = SignalScoutConfig.objects.for_team(team_id).filter(id=config_id, source_product=source_product).first()
    if config is None:
        return False
    update_fields: list[str] = ["updated_at"]
    if enabled is not None and enabled != config.enabled:
        config.enabled = enabled
        update_fields.append("enabled")
    if run_cron_schedule is not None and run_cron_schedule != config.run_cron_schedule:
        config.run_cron_schedule = run_cron_schedule
        config.schedule_changed_at = datetime.now(UTC)
        update_fields += ["run_cron_schedule", "schedule_changed_at"]
    stored_routes = (config.output_destinations or {}).get("messages")
    if output_destinations is not None and "messages" not in output_destinations and stored_routes:
        # Message routes are owner-set on the scout surface, so a source product's delivery update keeps them.
        output_destinations = {**output_destinations, "messages": stored_routes}
    if output_destinations is not None and output_destinations != config.output_destinations:
        config.output_destinations = output_destinations
        update_fields.append("output_destinations")
    if len(update_fields) > 1:
        config.save(update_fields=update_fields)
    return True


def delete_scout_for_source(*, team: "Team", source_product: str, config_id: str) -> bool:
    """Retire a source-owned scout for good: archive its skill and remove its config.

    Deleting only the config is not enough — the coordinator recreates a default config while the
    skill exists — so the skill is archived in the same transaction. Returns False when no scout
    with that config id belongs to the source.
    """
    from django.db import transaction  # noqa: PLC0415 — keeps the API surface off the import path

    from products.skills.backend.api.skill_services import (  # noqa: PLC0415 — keeps the API surface off the import path
        LLMSkillNotFoundError,
        archive_skill,
    )

    config = SignalScoutConfig.objects.for_team(team.id).filter(id=config_id, source_product=source_product).first()
    if config is None:
        return False
    with transaction.atomic():
        try:
            # No acting user: the owning product retires its own object's scout and has already
            # authorized that against the object, so the per-scout lifecycle lock does not apply.
            archive_skill(team, config.skill_name, acting_user=None)
        except LLMSkillNotFoundError:
            pass  # Already archived; the config is the orphan being cleaned up.
        config.delete()
    return True


@frozen
class SourceScout:
    """A scout another product created for one of its objects."""

    config_id: str
    skill_name: str
    enabled: bool
    created_at: datetime


@frozen
class ScoutStructuredRecord:
    """One record a scout submitted through its structured output channel."""

    payload: dict[str, Any]
    # The run's start, which is the event's timestamp: Signals stamps every record of a run with it.
    recorded_at: datetime
    skill_name: str
    run_id: str


# The structured output channel writes this event (see `scout_harness/tools/structured_output.py`).
_STRUCTURED_OUTPUT_EVENT = "$scout_structured_output"
# How many of the scouts' latest runs to look through, so a run that recorded nothing falls back
# to an earlier one.
_STRUCTURED_OUTPUT_RUN_LOOKBACK = 50
_STRUCTURED_OUTPUT_READ_LIMIT = 500
# Covers the precision the timestamp loses on its way through the events table.
_RUN_START_TOLERANCE = timedelta(seconds=1)


def scouts_for_source(
    team_id: int, source_product: str, source_id: str, *, tag: str | None = None
) -> list[SourceScout]:
    """The scouts recorded as belonging to one source object, oldest first, optionally narrowed to a tag."""
    configs = SignalScoutConfig.objects.for_team(team_id).filter(source_product=source_product, source_id=source_id)
    if tag is not None:
        configs = configs.filter(tags__contains=[tag])
    return [
        SourceScout(config_id=str(config_id), skill_name=skill_name, enabled=enabled, created_at=created_at)
        for config_id, skill_name, enabled, created_at in configs.order_by("created_at").values_list(
            "id", "skill_name", "enabled", "created_at"
        )
    ]


def source_scout_body_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@frozen
class SourceScoutSkill:
    """A source-owned scout's live skill text, for the source product to keep in step with its templates."""

    team_id: int
    skill_name: str
    source_id: str
    body: str
    version: int
    # What the source product recorded with `set_source_scout_template`, or None for a scout it never claimed.
    template: str | None
    template_hash: str | None


def source_scout_skill(team_id: int, skill_name: str) -> SourceScoutSkill | None:
    """A source-owned scout's latest live skill text, or None when the scout or its skill is gone."""
    from products.skills.backend.models.skills import (
        LLMSkill,  # noqa: PLC0415 — keeps the skills models off the facade's import path
    )

    source_id = (
        SignalScoutConfig.objects.for_team(team_id)
        .filter(skill_name=skill_name)
        .values_list("source_id", flat=True)
        .first()
    )
    skill = (
        LLMSkill.objects.filter(team_id=team_id, name=skill_name, is_latest=True, deleted=False)
        .only("team_id", "name", "body", "version", "metadata")
        .first()
    )
    if not source_id or skill is None:
        return None
    return SourceScoutSkill(
        team_id=team_id,
        skill_name=skill_name,
        source_id=source_id,
        body=skill.body,
        version=skill.version,
        template=(skill.metadata or {}).get(SOURCE_TEMPLATE_METADATA_KEY),
        template_hash=(skill.metadata or {}).get(SOURCE_TEMPLATE_HASH_METADATA_KEY),
    )


def set_source_scout_template(*, team_id: int, skill_name: str, version: int, template: str) -> bool:
    """Record that a scout's text at `version` is `template`'s, without a new version. False when it moved on."""
    from products.skills.backend.models.skills import (
        LLMSkill,  # noqa: PLC0415 — keeps the skills models off the facade's import path
    )

    with transaction.atomic():
        skill = (
            LLMSkill.objects.select_for_update()
            .filter(team_id=team_id, name=skill_name, version=version, is_latest=True, deleted=False)
            .first()
        )
        if skill is None:
            return False
        skill.metadata = {
            **(skill.metadata or {}),
            SOURCE_TEMPLATE_METADATA_KEY: template,
            SOURCE_TEMPLATE_HASH_METADATA_KEY: source_scout_body_hash(skill.body),
        }
        skill.save(update_fields=["metadata", "updated_at"])
    return True


def publish_source_scout_body(*, team_id: int, skill_name: str, base_version: int, body: str, template: str) -> bool:
    """Publish new template text as the scout's next skill version, unless someone published since `base_version`."""
    from products.skills.backend.api.skill_services import (  # noqa: PLC0415 — keeps the API surface off the import path
        LLMSkillNotFoundError,
        LLMSkillVersionConflictError,
        publish_skill_version,
    )

    try:
        publish_skill_version(
            Team.objects.get(pk=team_id),
            user=None,
            skill_name=skill_name,
            body=body,
            base_version=base_version,
            version_description="Updated to the latest template",
            system_metadata={
                SOURCE_TEMPLATE_METADATA_KEY: template,
                SOURCE_TEMPLATE_HASH_METADATA_KEY: source_scout_body_hash(body),
            },
        )
    except (LLMSkillNotFoundError, LLMSkillVersionConflictError):
        return False
    return True


def latest_structured_output_for_source(
    team_id: int, source_product: str, source_id: str, *, tag: str
) -> ScoutStructuredRecord | None:
    """The newest structured record any of a source object's scouts with `tag` submitted, or None.

    Records exist only as events, and anyone with the project's capture token can send an event
    with any name and properties. So a record counts only when its `run_id` is a run of one of
    those scouts and its timestamp is that run's start, which is how the structured output channel
    stamps every record. Run ids come from Postgres and are not public.
    """
    config_ids = list(
        SignalScoutConfig.objects.for_team(team_id)
        .filter(source_product=source_product, source_id=source_id, tags__contains=[tag])
        .values_list("id", flat=True)
    )
    if not config_ids:
        return None
    runs = {
        str(run_id): (run_team_id, skill_name, created_at)
        for run_id, run_team_id, skill_name, created_at in SignalScoutRun.objects.for_team(team_id)
        .filter(scout_config_id__in=config_ids)
        .order_by("-created_at")
        .values_list("id", "team_id", "skill_name", "created_at")[:_STRUCTURED_OUTPUT_RUN_LOOKBACK]
    }
    if not runs:
        return None
    # Scout configs and their runs live on the canonical team, so the events do too.
    team = Team.objects.get(pk=next(iter(runs.values()))[0])
    starts = [created_at for _, _, created_at in runs.values()]

    tag_queries(product=Product.SIGNALS, feature=Feature.QUERY)
    result = execute_hogql_query(
        query_type="SignalsLatestStructuredOutputForSource",
        query="""
            SELECT properties.output, timestamp, properties.run_id
            FROM events
            WHERE event = {event}
              AND properties.run_id IN {run_ids}
              AND timestamp >= {since}
              AND timestamp <= {until}
            ORDER BY timestamp DESC
            LIMIT {limit}
        """,
        team=team,
        placeholders={
            "event": ast.Constant(value=_STRUCTURED_OUTPUT_EVENT),
            "run_ids": ast.Tuple(exprs=[ast.Constant(value=run_id) for run_id in runs]),
            "since": ast.Constant(value=min(starts) - _RUN_START_TOLERANCE),
            "until": ast.Constant(value=max(starts) + _RUN_START_TOLERANCE),
            "limit": ast.Constant(value=_STRUCTURED_OUTPUT_READ_LIMIT),
        },
    )
    for output, timestamp, run_id in result.results:
        _, skill_name, run_start = runs[str(run_id)]
        if not isinstance(timestamp, datetime) or abs(_as_utc(timestamp) - _as_utc(run_start)) > _RUN_START_TOLERANCE:
            # A real run id with a timestamp the channel never writes was sent by something else.
            continue
        try:
            payload = json.loads(output) if isinstance(output, str) else output
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return ScoutStructuredRecord(
                payload=payload, recorded_at=run_start, skill_name=skill_name, run_id=str(run_id)
            )
    return None


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def repair_report_actionability_cache(
    *, team_id: int | None, batch_size: int, after: str | None = None
) -> Iterator[RepairedBatch]:
    """Recompute the cached actionability of every report from its artefact log, in batches.

    For the `backfill_report_actionability` command. Receivers keep the cache current on every
    artefact write, so this only repairs rows that drifted.
    """
    return repair_latest_actionability(team_id=team_id, batch_size=batch_size, after=after)


def resolve_audit_actor_for_team(team_id: int) -> int | None:
    from products.signals.backend.temporal.agentic import (
        resolve_acting_user_id_for_team,  # noqa: PLC0415 — keeps Temporal agent dependencies off the facade import path
    )

    return resolve_acting_user_id_for_team(team_id)


def retract_source_signals(*, team: "Team", source_product: str, source_type: str, source_id: str) -> int:
    """Replace a source record's signal embeddings with an empty deleted row.

    Returns how many documents were re-emitted. Zero when the source never emitted.
    """
    from products.signals.backend.temporal.signal_queries import (  # noqa: PLC0415
        retract_source_signals as _retract_source_signals,
    )

    return _retract_source_signals(
        team=team, source_product=source_product, source_type=source_type, source_id=source_id
    )


def scout_creation_available(*, team_id: int, user_id: int) -> bool:
    """Whether to offer the user scout creation on the team's project.

    The create endpoint's permission checks run on the requested team: project access and editor
    access to skills. Two more checks run on the canonical project: it runs scouts (enrollment in the
    `signals-scout` flag payload), and the user passes the endpoint's own check (editor access to skills).
    """
    from products.signals.backend.scout_harness.team_limits import (
        team_is_enrolled,  # noqa: PLC0415 — keeps the flag-reading harness module off the facade import path
    )

    team = Team.objects.select_related("parent_team").filter(id=team_id).first()
    user = User.objects.filter(id=user_id, is_active=True).first()
    if team is None or user is None:
        return False
    requested_team_access = UserAccessControl(user=user, team=team)
    if not requested_team_access.has_project_access:
        return False
    if not requested_team_access.check_access_level_for_resource("llm_skill", "editor"):
        return False
    canonical_team = team.parent_team or team
    if not team_is_enrolled(canonical_team.id):
        return False
    return can_create_scout(user, canonical_team)


def enable_scout_for_product(
    *,
    team: "Team",
    skill_name: str,
    source_product: str,
    acting_user: "User",
    write_scopes: Sequence[str] = (),
) -> bool:
    """Switch a canonical scout on for a project because a person asked for it in another product.

    The project gets that one skill and an enabled config the product owns. `acting_user` becomes
    the person the runs act as, because they turned the feature on. `write_scopes` is limited to
    `SCOUT_GRANTABLE_WRITE_SCOPES`, and a new scout holds them on top of `SCOUT_DEFAULT_WRITE_SCOPES`.
    The caller must already have checked that this person may grant those scopes. It applies the
    same rules as the scout config API: the person needs editor access to skills, a new scout must
    fit the project's enabled-scout limit, and only a project admin or the person the runs act as
    may give a new scout more than the default scopes or widen an existing grant.
    Returns False without writing when a rule refuses, when the organization has not approved AI data processing, when the scout
    is paused by a person or by the system.
    """
    from posthog.temporal.oauth import (  # noqa: PLC0415 — keeps the token module off the facade's import path
        SCOUT_DEFAULT_WRITE_SCOPES,
        SCOUT_GRANTABLE_WRITE_SCOPES,
    )

    from products.access_control.backend.facade.user_access_control import (  # noqa: PLC0415 — keeps access control off the facade's import path
        UserAccessControl,
    )
    from products.signals.backend.scout_harness.config_registry import (  # noqa: PLC0415 — keeps the scout registry off the facade's import path
        enabled_scout_count,
    )
    from products.signals.backend.scout_harness.lazy_seed import (  # noqa: PLC0415 — keeps the skill seeding modules off the facade's import path
        canonical_config_tags_for,
        canonical_display_name_for,
        canonical_skill_names,
        canonical_structured_output_schema_for,
        sync_canonical_skills,
    )
    from products.signals.backend.scout_harness.team_limits import (  # noqa: PLC0415 — keeps the flag payload reader off the facade's import path
        max_enabled_scouts_for_team,
    )

    if skill_name not in canonical_skill_names():
        raise ValueError(f"{skill_name} is not a canonical scout")
    if team.organization.is_ai_data_processing_approved is not True:
        return False
    scopes = sorted(set(write_scopes) & SCOUT_GRANTABLE_WRITE_SCOPES)
    if not UserAccessControl(user=acting_user, team=team).check_access_level_for_resource("llm_skill", "editor"):
        return False

    sync_canonical_skills(team, withheld_skill_names=canonical_skill_names() - {skill_name})
    defaults: dict[str, Any] = {
        "source_product": source_product,
        "enabled": True,
        "write_scopes": sorted(SCOUT_DEFAULT_WRITE_SCOPES | set(scopes)),
        "created_by": acting_user,
        "enabled_by": acting_user,
    }
    if tags := canonical_config_tags_for(skill_name):
        defaults["tags"] = list(tags)
    if display_name := canonical_display_name_for(skill_name):
        defaults["display_name"] = display_name
    if schema := canonical_structured_output_schema_for(skill_name):
        defaults["structured_output_schema"] = schema
    # Resolved before the transaction, so the flag read never happens while the row lock is held.
    max_enabled_scouts = max_enabled_scouts_for_team(team.id)
    with transaction.atomic():
        config = SignalScoutConfig.objects.for_team(team.id).select_for_update().filter(skill_name=skill_name).first()
        if config is None:
            if enabled_scout_count(team.id, exclude_skill=skill_name) >= max_enabled_scouts:
                return False
            if set(scopes) - SCOUT_DEFAULT_WRITE_SCOPES and not _may_grant_scout_scopes(
                team=team, skill_name=skill_name, config=None, acting_user=acting_user
            ):
                return False
            config, created = SignalScoutConfig.objects.for_team(team.id).get_or_create(
                team_id=team.id, skill_name=skill_name, defaults=defaults
            )
            if created:
                return True
        # A paused config stays paused, whether a person or a system breaker paused it.
        if not config.enabled:
            return False
        # A scout a person set up keeps its other settings. It still gains this product's scopes when the person
        # may grant them, because without them its runs cannot do what the person just asked the product for.
        granted = sorted(set(config.write_scopes or []) | set(scopes))
        if granted != sorted(config.write_scopes or []):
            if not _may_grant_scout_scopes(team=team, skill_name=skill_name, config=config, acting_user=acting_user):
                return False
            config.write_scopes = granted
            config.save(update_fields=["write_scopes", "updated_at"])
    return True


def _may_grant_scout_scopes(
    *, team: "Team", skill_name: str, config: SignalScoutConfig | None, acting_user: "User"
) -> bool:
    """Whether this person may give a scout write access, given that its runs act as the person `resolve_scout_acting_user_id` names."""
    from posthog.models.organization import (
        OrganizationMembership,  # noqa: PLC0415 — keeps the membership model off the facade's import path
    )
    from posthog.user_permissions import (
        UserPermissions,  # noqa: PLC0415 — keeps the permission resolver off the facade's import path
    )

    from products.signals.backend.scout_harness.skill_loader import (  # noqa: PLC0415 — keeps the skill loader off the facade's import path
        resolve_scout_acting_user_id,
    )

    level = UserPermissions(user=acting_user, team=team).current_team.effective_membership_level
    if level is not None and level >= OrganizationMembership.Level.ADMIN:
        return True
    acting_user_id = resolve_scout_acting_user_id(team, skill_name, config)
    # A new config records the requester as its enabler, so without a skill author its runs act as them.
    if config is None and acting_user_id is None:
        return True
    return acting_user_id == acting_user.pk


class ScoutEnableRefusal(StrEnum):
    AI_NOT_APPROVED = "ai_not_approved"
    NO_SKILL_ACCESS = "no_skill_access"
    AT_LIMIT = "at_limit"
    NOT_SKILL_AUTHOR = "not_skill_author"


def scout_enable_refusal_for_product(
    *, team: "Team", skill_name: str, acting_user: "User", write_scopes: Sequence[str] = ()
) -> ScoutEnableRefusal | None:
    """Why `enable_scout_for_product` would create no scout for this person, without writing anything.

    Returns None when the project already has a config for the skill, paused or not, because switching
    the feature on then creates nothing new. A caller asks before it saves the person's choice, so a
    refused choice is never stored.
    """
    from products.signals.backend.scout_harness.config_registry import (  # noqa: PLC0415 — keeps the scout registry off the facade's import path
        enabled_scout_count,
    )
    from products.signals.backend.scout_harness.team_limits import (  # noqa: PLC0415 — keeps the flag payload reader off the facade's import path
        max_enabled_scouts_for_team,
    )

    if SignalScoutConfig.objects.for_team(team.id).filter(skill_name=skill_name).exists():
        return None
    if team.organization.is_ai_data_processing_approved is not True:
        return ScoutEnableRefusal.AI_NOT_APPROVED
    if not UserAccessControl(user=acting_user, team=team).check_access_level_for_resource("llm_skill", "editor"):
        return ScoutEnableRefusal.NO_SKILL_ACCESS
    if enabled_scout_count(team.id, exclude_skill=skill_name) >= max_enabled_scouts_for_team(team.id):
        return ScoutEnableRefusal.AT_LIMIT
    if write_scopes and not _may_grant_scout_scopes(
        team=team, skill_name=skill_name, config=None, acting_user=acting_user
    ):
        return ScoutEnableRefusal.NOT_SKILL_AUTHOR
    return None


@frozen
class ScoutSchedule:
    """Roughly when a product's scout last looked at its surface and when it looks next."""

    # The last dispatch or pre-check. A dispatch can still end without a run, for example over quota.
    last_checked_at: datetime | None
    # None before the first run, while the scout is paused, and when a cron schedule or a backoff decides it.
    next_check_at: datetime | None


def scout_schedule_for_product(*, team_id: int, skill_name: str) -> ScoutSchedule | None:
    """The scout's last check and estimated next one, or None when the project has no config for it.

    A pre-check that skips the run still counts as a check, because the scout looked and found nothing new.
    """
    config = (
        SignalScoutConfig.objects.for_team(team_id)
        .filter(skill_name=skill_name)
        .only(
            "enabled",
            "last_run_at",
            "last_precheck_at",
            "run_interval_minutes",
            "run_cron_schedule",
            "background_backoff_level",
        )
        .first()
    )
    if config is None:
        return None
    checks = [moment for moment in (config.last_run_at, config.last_precheck_at) if moment is not None]
    on_plain_interval = config.enabled and not config.run_cron_schedule and not config.background_backoff_level
    next_check_at = (
        config.last_run_at + timedelta(minutes=config.run_interval_minutes)
        if on_plain_interval and config.last_run_at is not None
        else None
    )
    return ScoutSchedule(last_checked_at=max(checks) if checks else None, next_check_at=next_check_at)


def scout_status_for_product(*, team_id: int, skill_name: str) -> str | None:
    """The scout config's status for the skill, or None when the project has no config for it."""
    return (
        SignalScoutConfig.objects.for_team(team_id)
        .filter(skill_name=skill_name)
        .values_list("status", flat=True)
        .first()
    )


def scout_emits_for_product(*, team_id: int, skill_name: str) -> bool | None:
    """Whether the scout config for the skill writes what it finds, or None when the project has no config for it.

    False is a dry run: the scout runs and logs, but gets no write scopes, so it files nothing.
    """
    return (
        SignalScoutConfig.objects.for_team(team_id).filter(skill_name=skill_name).values_list("emit", flat=True).first()
    )


def disable_scout_for_product(*, team_id: int, skill_name: str, source_product: str) -> bool:
    """Remove the config a product created when it switched a scout on.

    A config the product did not create is left alone, so a scout a person set up keeps running. A
    paused config is kept, whether a person or the system paused it, so the pause still holds if the
    product switches the scout on again. A lifecycle-locked config is kept too, because only a project
    admin or the person its runs act as may remove it. The run history stays. Returns False when nothing was removed.
    """
    deleted, _ = (
        SignalScoutConfig.objects.for_team(team_id)
        .filter(skill_name=skill_name, source_product=source_product, enabled=True, lifecycle_locked=False)
        .delete()
    )
    return deleted > 0


def notify_report_task_push(
    *,
    team_id: int,
    task_id: str,
    run_id: str,
    kind: str,
    pull_request_url: str | None = None,
    on_enqueued: Callable[[], None] | None = None,
) -> bool:
    from products.signals.backend.inbox_push_notifications import (
        notify_report_task_update,  # noqa: PLC0415 — keep the sender off the facade import path
    )
    from products.tasks.backend.models import TaskRun  # noqa: PLC0415 — legacy task storage shared with signals

    task_run = TaskRun.objects.filter(team_id=team_id, task_id=task_id, id=run_id).select_related("task").first()
    return (
        notify_report_task_update(
            task_run=task_run, kind=kind, pull_request_url=pull_request_url, on_enqueued=on_enqueued
        )
        if task_run is not None
        else False
    )
