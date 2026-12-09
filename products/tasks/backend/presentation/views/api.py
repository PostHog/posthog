import os
import re
import json
import asyncio
import dataclasses
from collections.abc import AsyncGenerator, Iterable, Iterator, Mapping
from contextlib import contextmanager
from time import perf_counter
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import parse_qs, quote, urlparse
from uuid import UUID, uuid4

from django.conf import settings
from django.db import IntegrityError
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.utils.html import escape
from django.utils.http import content_disposition_header

import pydantic
import requests as http_requests
import structlog
import posthoganalytics
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import (
    APIException,
    NotAuthenticated,
    NotFound,
    ParseError,
    PermissionDenied,
    Throttled,
    ValidationError,
)
from rest_framework.parsers import BaseParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle, UserRateThrottle
from rest_framework.views import APIView

from posthog.schema import QuerySchemaRoot

from posthog.api.mixins import ResponseDeclaration, validated_request
from posthog.api.pagination import PrecountedLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.streaming import sse_streaming_response
from posthog.api.utils import ServerTimingsGathered
from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.clickhouse.query_tagging import tag_queries
from posthog.event_usage import groups
from posthog.exceptions import InsufficientScope
from posthog.middleware import is_read_only_impersonation
from posthog.models import Team, User
from posthog.models.integration.codex import CodexAuthError, CodexReauthRequired
from posthog.permissions import (
    APIScopePermission,
    get_authenticator_scoped_team_ids,
    get_authenticator_scopes,
    is_mcp_built_in_agent_oauth_request,
    scopes_missing_after_legacy_fallback,
)
from posthog.rate_limit import TaskRunChartRenderThrottle
from posthog.renderers import ServerSentEventRenderer
from posthog.schema_migrations.upgrade import upgrade
from posthog.security.outbound_proxy import internal_requests_session
from posthog.temporal.oauth import SANDBOX_OAUTH_APP_CLIENT_IDS
from posthog.token_bucket import (
    BucketDecision,
    BucketUnavailable,
    Budget,
    consume as consume_token_bucket,
    refund as refund_token_bucket,
)
from posthog.utils import absolute_uri

from products.exports.backend.facade.api import render_png_export

if TYPE_CHECKING:
    from products.exports.backend.facade.api import ExportedAsset

from products.tasks.backend.facade import (
    access as tasks_access,
    agent_run_starts as tasks_agent_run_starts,
    api as tasks_facade,
    cancellation as tasks_cancellation,
    contracts as tasks_contracts,
)
from products.tasks.backend.facade.access import (
    code_access_required_response,
    compute_quota_limit_response,
    usage_limit_response,
)
from products.tasks.backend.facade.api import asks_for_run, idempotent_request, uses_public_create
from products.tasks.backend.facade.billing import TaskTokenUsageUnavailable, get_task_compute_cost, get_task_usage
from products.tasks.backend.facade.client_provenance import (
    TASK_CLIENT_PROVENANCE_HEADER,
    get_oauth_access_token,
    get_task_client_provenance,
    is_interactive_desktop_grant,
    is_sandbox_oauth_request,
    is_sandbox_origin_request,
)
from products.tasks.backend.facade.compute_quota import ComputeBillingLimitExceeded
from products.tasks.backend.facade.contracts import TaskAnalysisError, TaskRunLogAppendUnserialized
from products.tasks.backend.facade.desktop_gateway import posthog_code_plan
from products.tasks.backend.facade.metrics import (
    StreamConnectionOutcome,
    StreamTokenRoute,
    observe_stream_backlog_bytes,
    observe_stream_backlog_gap,
    observe_stream_backlog_oversized,
    observe_stream_backlog_served,
    observe_stream_backlog_throttled,
    observe_stream_connection_closed,
    observe_stream_connection_opened,
    observe_stream_length_on_connect,
    observe_stream_resume_gap,
    observe_stream_token_routed,
)
from products.tasks.backend.facade.model_catalogue import (
    FREE_TIER_PIN_KEY,
    TASK_RUN_GATEWAY_PRODUCT,
    plan_model_choices,
)
from products.tasks.backend.facade.model_override import RunModelSelection, with_prompt_model_switch
from products.tasks.backend.facade.profiles import find_task_profile, public_profile_for_origin
from products.tasks.backend.facade.run_config import (
    WARMABLE_ORIGIN_PRODUCTS,
    RunSource,
    TaskArtifactAdapter,
    TaskArtifactType,
    get_model_access_error,
)
from products.tasks.backend.facade.streams import (
    MAX_IDENTIFIER_CHARS,
    TASK_RUN_STREAM_WAIT_DELAY_INCREMENT_SECONDS,
    TASK_RUN_STREAM_WAIT_INITIAL_DELAY_SECONDS,
    TASK_RUN_STREAM_WAIT_MAX_DELAY_SECONDS,
    TASK_RUN_STREAM_WAIT_TIMEOUT_SECONDS,
    TaskRunRedisStream,
    TaskRunStreamBacklogIndex,
    TaskRunStreamError,
    format_log_cursor,
    get_task_run_stream_key,
    parse_log_cursor,
    run_stream_presence_gated,
    run_stream_thin_tail,
    run_uses_dedicated_stream,
    session_update_type,
)
from products.tasks.backend.presentation import run_context
from products.tasks.backend.presentation.serializers import (
    TASK_RUN_LOG_PAGE_FIELDS,
    ConnectionTokenResponseSerializer,
    LegacyDesktopAccessResponseSerializer,
    ModelCatalogueResponseSerializer,
    PinnedTaskIdsResponseSerializer,
    RepositoryReadinessQuerySerializer,
    RepositoryReadinessResponseSerializer,
    SandboxCustomImageBuildSerializer,
    SandboxCustomImageListQuerySerializer,
    SandboxCustomImageSerializer,
    SandboxCustomImageUpdateSerializer,
    SandboxCustomImageWriteSerializer,
    SandboxEnvironmentSerializer,
    SandboxEnvironmentWriteSerializer,
    SlackThreadContextQuerySerializer,
    SlackThreadContextResponseSerializer,
    SlackThreadContextThreadSerializer,
    StreamReadTokenQuerySerializer,
    StreamReadTokenResponseSerializer,
    TaskArtifactsResponseSerializer,
    TaskBasicSerializer,
    TaskCommentDetailQuerySerializer,
    TaskCommentDetailSerializer,
    TaskCommentsQuerySerializer,
    TaskCommentsResponseSerializer,
    TaskCreateResponseSerializer,
    TaskCreateSerializer,
    TaskHandoffRequestSerializer,
    TaskListItemSerializer,
    TaskListQuerySerializer,
    TaskPinRequestSerializer,
    TaskPinResponseSerializer,
    TaskPresenceBeaconRequestSerializer,
    TaskPullRequestTitlesRequestSerializer,
    TaskPullRequestTitlesSerializer,
    TaskRepositoriesResponseSerializer,
    TaskRunAnalysisActivityRequestSerializer,
    TaskRunAnalysisActivityResponseSerializer,
    TaskRunAnalyzeResponseSerializer,
    TaskRunAppendLogRequestSerializer,
    TaskRunArtifactPresignRequestSerializer,
    TaskRunArtifactPresignResponseSerializer,
    TaskRunArtifactPreviewResponseSerializer,
    TaskRunArtifactsDismissRequestSerializer,
    TaskRunArtifactsDismissResponseSerializer,
    TaskRunArtifactsFinalizeUploadRequestSerializer,
    TaskRunArtifactsFinalizeUploadResponseSerializer,
    TaskRunArtifactsPrepareUploadRequestSerializer,
    TaskRunArtifactsPrepareUploadResponseSerializer,
    TaskRunArtifactsUploadRequestSerializer,
    TaskRunArtifactsUploadResponseSerializer,
    TaskRunBootstrapCreateRequestSerializer,
    TaskRunCancelRequestSerializer,
    TaskRunCommandRequestSerializer,
    TaskRunCommandResponseSerializer,
    TaskRunComputeUsageResponseSerializer,
    TaskRunCreateRequestSchemaSerializer,
    TaskRunCreateRequestSerializer,
    TaskRunDetailSerializer,
    TaskRunErrorResponseSerializer,
    TaskRunLivingArtifactChartRequestSerializer,
    TaskRunLivingArtifactChartResponseSerializer,
    TaskRunLivingArtifactCreateRequestSerializer,
    TaskRunLivingArtifactEditRequestSerializer,
    TaskRunLivingArtifactOpenResponseSerializer,
    TaskRunLivingArtifactResponseSerializer,
    TaskRunLivingArtifactsResponseSerializer,
    TaskRunLogPageResponseSerializer,
    TaskRunLogsOutput,
    TaskRunLogsQuerySerializer,
    TaskRunLogsScope,
    TaskRunLogsView,
    TaskRunPostHogReferencesRequestSerializer,
    TaskRunPostHogReferencesResponseSerializer,
    TaskRunRelayMessageRequestSerializer,
    TaskRunRelayMessageResponseSerializer,
    TaskRunResponseSerializer,
    TaskRunSessionLogsQuerySerializer,
    TaskRunSetOutputRequestSerializer,
    TaskRunSetSummaryRequestSerializer,
    TaskRunStartRequestSerializer,
    TaskRunSubscriptionTokenRequestSerializer,
    TaskRunSubscriptionTokenResponseSerializer,
    TaskRunUpdateSerializer,
    TaskSearchQuerySerializer,
    TaskSearchResultSerializer,
    TaskSerializer,
    TaskSessionResponseSerializer,
    TaskSessionSyncResponseSerializer,
    TaskSourcesResponseSerializer,
    TaskStagedArtifactsFinalizeUploadRequestSerializer,
    TaskStagedArtifactsFinalizeUploadResponseSerializer,
    TaskStagedArtifactsPrepareUploadRequestSerializer,
    TaskStagedArtifactsPrepareUploadResponseSerializer,
    TaskSummariesRequestSerializer,
    TaskSummarySerializer,
    TaskUsageResponseSerializer,
    TaskWriteSerializer,
    WarmTaskRequestSerializer,
    WarmTaskResponseSerializer,
    WarmTaskResumeRequestSerializer,
    WarmTaskResumeResponseSerializer,
    WizardCloudRunSerializer,
)
from products.tasks.backend.presentation.task_review_serializers import TaskReviewQuerySerializer, TaskReviewSerializer
from products.tasks.backend.presentation.views.artifact_preview import create_artifact_preview_url

from ee.hogai.utils.aio import async_to_sync


class OctetStreamParser(BaseParser):
    media_type = "application/octet-stream"

    def parse(self, stream, media_type=None, parser_context=None):
        request = (parser_context or {}).get("request")
        raw_content_length = request.META.get("CONTENT_LENGTH") if request is not None else None
        if not isinstance(raw_content_length, str):
            raise ParseError("A valid Content-Length header is required")
        try:
            content_length = int(raw_content_length)
        except ValueError as error:
            raise ParseError("A valid Content-Length header is required") from error
        if content_length < 0 or content_length > tasks_facade.TASK_SESSION_MAX_SIZE_BYTES:
            raise ParseError("The task session content size is invalid")

        content = stream.read(tasks_facade.TASK_SESSION_MAX_SIZE_BYTES + 1)
        if len(content) > tasks_facade.TASK_SESSION_MAX_SIZE_BYTES:
            raise ParseError("The task session content size is invalid")
        return content


logger = structlog.get_logger(__name__)


def _log_field(value: object) -> str | None:
    return None if value is None else str(value)[:MAX_IDENTIFIER_CHARS]


def _agent_run_disabled_response() -> Response:
    return Response(
        TaskRunErrorResponseSerializer({"error": "Agent-started task runs are not enabled for this project"}).data,
        status=status.HTTP_403_FORBIDDEN,
    )


_SANDBOX_RUN_DISABLED_MESSAGE = "Task sandboxes cannot start this kind of run"
_TASK_REPOSITORY_FIELDS = (
    "repository",
    "repositories",
    "repository_integration",
    "github_integration",
    "github_user_integration",
)


def _sandbox_run_disabled_response() -> Response:
    return Response(
        TaskRunErrorResponseSerializer({"error": _SANDBOX_RUN_DISABLED_MESSAGE}).data,
        status=status.HTTP_403_FORBIDDEN,
    )


_SANDBOX_RUN_START_DENIAL_MESSAGES: dict[tasks_contracts.SandboxRunStartDenial, str] = {
    tasks_contracts.SandboxRunStartDenial.NO_ACTOR: (
        "This sandbox is not linked to a run of a task that its user created, so it cannot start task runs. "
        "A person must start this run."
    ),
    tasks_contracts.SandboxRunStartDenial.NESTED: (
        "This run was started from inside a task, so it cannot start more task runs. A person must start this run."
    ),
    tasks_contracts.SandboxRunStartDenial.RESTRICTED: (
        "This run has limited access, so it cannot start task runs. A person must start this run."
    ),
}


def _sandbox_run_start_denied_response(denial: tasks_contracts.SandboxRunStartDenial) -> Response:
    return Response(
        TaskRunErrorResponseSerializer({"error": _SANDBOX_RUN_START_DENIAL_MESSAGES[denial], "code": denial}).data,
        status=status.HTTP_403_FORBIDDEN,
    )


def _agent_run_rate_limited_response(code: str, detail: str) -> Response:
    return Response(
        TaskRunErrorResponseSerializer({"type": "rate_limit", "code": code, "error": detail}).data,
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


TASKS_PREWARM_SANDBOX_FLAG = "tasks-prewarm-sandbox"

WARM_SANDBOX_FLAGS_BY_ORIGIN_PRODUCT: dict[str, str] = {
    tasks_facade.TaskOriginProduct.USER_CREATED: TASKS_PREWARM_SANDBOX_FLAG,
}

# Origins that warm for every user, with no flag left to evaluate.
WARM_SANDBOX_UNGATED_ORIGIN_PRODUCTS: frozenset[str] = frozenset(
    {
        tasks_facade.TaskOriginProduct.SIGNAL_REPORT,
    }
)

# Detail-route lookup pattern for viewsets keyed on a UUID primary key. Keeps the router from
# matching an unknown collection path as a pk and passing a non-UUID string to the ORM.
UUID_LOOKUP_REGEX = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

TASK_RUN_STREAM_KEEPALIVE_INTERVAL_SECONDS = 20.0
TASK_RUN_STREAM_KEEPALIVE_EVENT_NAME = "keepalive"
TASK_RUN_STREAM_KEEPALIVE_PAYLOAD = {"type": "keepalive"}
# Long-lived SSE connections pin worker processes during recycle-drain, so
# cap each one: emit `event: end` so clients can tell rotation from run
# completion, then close. Clients resume from their Last-Event-ID cursor.
TASK_RUN_STREAM_CONNECTION_MAX_SECONDS = 15 * 60
TASK_RUN_STREAM_END_EVENT_NAME = "end"
TASK_RUN_STREAM_ROTATED_PAYLOAD = {"type": "rotated"}
# Distinct from the rotation `end` event above: this fires once when the run itself
# completes, so clients stop reconnecting instead of resuming from Last-Event-ID.
TASK_RUN_STREAM_COMPLETE_EVENT_NAME = "stream-end"
# A backlog replay holds its whole parsed run log in memory for the length of the
# replay, and SSE admission is shared across endpoints with no per-user bound, so
# concurrent replays are budgeted by byte size per process. All mutation happens
# on the event loop with no await between check and update, so a plain int is safe.
_backlog_inflight_bytes = 0


def _try_reserve_backlog_bytes(size_bytes: int) -> bool:
    global _backlog_inflight_bytes
    if _backlog_inflight_bytes + size_bytes > settings.TASK_RUN_STREAM_BACKLOG_INFLIGHT_MAX_BYTES:
        return False
    _backlog_inflight_bytes += size_bytes
    return True


def _release_backlog_bytes(size_bytes: int) -> None:
    global _backlog_inflight_bytes
    _backlog_inflight_bytes -= size_bytes


def _parse_backlog(log_content: str) -> tuple[list[dict], TaskRunStreamBacklogIndex]:
    # Runs via asyncio.to_thread: parsing a log at the byte cap takes long
    # enough to stall every other stream on the ASGI event loop.
    entries = list(tasks_facade.parse_task_run_log_entries(log_content))
    return entries, TaskRunStreamBacklogIndex(entries)


TASK_RUN_ARTIFACT_UPLOAD_FORM_OVERHEAD_BYTES = 64 * 1024
TASKS_MCP_AGENT_RUN_START_FLAG = "tasks-mcp-agent-run-start"


SESSION_LOG_PAGE_MAX_BYTES = 16 * 1024 * 1024

TASK_RUN_LOGS_DESCRIPTION = (
    "Fetch the logs for a task run as JSONL. If the run resumes from "
    "another (state.resume_from_run_id), each ancestor's log is "
    "concatenated first (oldest ancestor → ... → this run) so resume "
    "consumers see a single continuous history. A resumed Pi run "
    "includes the earlier runs of its task session the same way, each "
    "preceded by a pi_run_started entry that names its run. For a live "
    "presence-gated run, the request marks the stream as watched before "
    "it reads the log, so events after the snapshot reach the live stream. A read with limit, after, "
    "event_types, exclude_types or output=json does not mark it. Pass tail_bytes to read only "
    "the latest turns first, add before to page back through older turns, or add start to read every "
    "entry after the ones a client holds. X-Log-Origin names the first run of the chain: indexes from responses "
    "with different origins do not match. With tail_bytes, a Pi run returns its full log without the X-Log "
    "headers. Without tail_bytes, pass start and limit to read the log in pages of entries, and after, "
    "event_types or exclude_types to read only the matching entries. The type of an entry is the sessionUpdate "
    "of a session/update notification, or else its notification method. Pass output=json to read a page as a "
    "JSON object. Pass view=thread to drop the duplicate tool response copy that a rendered conversation does "
    "not use. Pass scope=run to read only this run's own log."
)
TASK_RUN_LOGS_RESPONSES: dict[int, ResponseDeclaration] = {
    200: OpenApiResponse(
        response=TaskRunLogPageResponseSerializer,
        description="Log content as JSONL, or with output=json a JSON object with entries, offset and count",
    ),
    404: OpenApiResponse(description="Task run not found"),
}


def _log_types(types: str | None) -> frozenset[str]:
    if not types:
        return frozenset()
    return frozenset(name.strip() for name in types.split(",") if name.strip())


def _log_entry_objects(content: str) -> list[object]:
    entries: list[object] = []
    for line in content.split("\n"):
        if line.strip():
            try:
                entries.append(json.loads(line))
            except ValueError:
                entries.append({"unparseable_line": line})
    return entries


@contextmanager
def _run_context_denied() -> Iterator[None]:
    try:
        yield
    except tasks_contracts.TaskRunContextUnreadable:
        raise PermissionDenied("The analytics data in this task run is not available to you.")


def _log_filter(query: dict) -> tasks_contracts.TaskRunLogFilter:
    return tasks_contracts.TaskRunLogFilter(
        after=query.get("after"),
        event_types=_log_types(query.get("event_types")),
        exclude_types=_log_types(query.get("exclude_types")),
    )


def _task_done_response() -> Response:
    return Response(
        TaskRunErrorResponseSerializer({"error": str(tasks_facade.TaskDoneError())}).data,
        status=status.HTTP_409_CONFLICT,
    )


def _run_in_progress_response() -> Response:
    return Response(
        TaskRunErrorResponseSerializer({"error": str(tasks_facade.TaskRunAlreadyLiveError())}).data,
        status=status.HTTP_409_CONFLICT,
    )


def _wake_refusal_response(code: str | None) -> Response | None:
    if code == "task_done":
        return _task_done_response()
    if code == "run_in_progress":
        return _run_in_progress_response()
    return None


def _is_internal_debug_team(team_id: int | None) -> bool:
    if settings.DEBUG and not settings.TEST:
        return team_id == 1
    return team_id == 2 and settings.CLOUD_DEPLOYMENT == "US"


def _can_bypass_visibility(request, team_id: int | None) -> bool:
    """Allow explicit cross-owner reads only in local development."""
    return (
        settings.DEBUG
        and not settings.TEST
        and _is_internal_debug_team(team_id)
        and request.query_params.get("ph_debug") == "true"
    )


def _agent_run_enabled(request, team) -> bool:
    if not _is_internal_debug_team(team.id):
        return False
    distinct_id = getattr(request.user, "distinct_id", None) or str(getattr(request.user, "uuid", ""))
    try:
        return bool(
            posthoganalytics.feature_enabled(
                TASKS_MCP_AGENT_RUN_START_FLAG,
                distinct_id,
                groups={"organization": str(team.organization_id), "project": str(team.uuid)},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )
    except Exception:
        logger.exception("Failed to evaluate agent run feature flag")
        return False


class _SchemaAwareLimitOffsetPagination(PrecountedLimitOffsetPagination):
    """LimitOffsetPagination subclass that surfaces `default_limit` and the bounds in the OpenAPI schema."""

    def get_schema_operation_parameters(self, view):
        parameters = super().get_schema_operation_parameters(view)
        for parameter in parameters:
            if parameter.get("name") == self.limit_query_param:
                parameter["schema"]["default"] = self.default_limit
                parameter["schema"]["minimum"] = 1
            elif parameter.get("name") == self.offset_query_param:
                parameter["schema"]["default"] = 0
                parameter["schema"]["minimum"] = 0
        return parameters


class TasksPagination(_SchemaAwareLimitOffsetPagination):
    default_limit = 50
    max_limit = 100


def _parse_slack_thread_url(url: str) -> tuple[str, str] | None:
    """Parse a Slack permalink into `(channel, thread_ts)`"""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    match = re.search(r"/archives/(?P<channel>[A-Z0-9]+)/p(?P<ts>\d+)", parsed.path)
    if not match:
        return None
    channel = match.group("channel")
    # Reply permalinks put the parent thread_ts in the query string; that wins over the in-path ts.
    thread_ts_from_query = parse_qs(parsed.query).get("thread_ts", [None])[0]
    if thread_ts_from_query:
        return channel, thread_ts_from_query
    raw_ts = match.group("ts")
    if len(raw_ts) < 7:
        return None
    return channel, f"{raw_ts[:-6]}.{raw_ts[-6:]}"


class TaskUsageUpstreamUnavailable(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "Task usage is temporarily unavailable."
    default_code = "task_usage_upstream_unavailable"


def _requests_signal_report_origin(data: dict) -> bool:
    if data.get("origin_product") == "signal_report":
        return True
    profile_key = data.get("profile")
    profile = find_task_profile(profile_key) if isinstance(profile_key, str) else None
    return profile is not None and profile.origin_product == "signal_report"


_REPORT_RUN_REFUSING_THROTTLE_ATTR = "report_task_run_refusing_throttle"


class TaskRunComputeUsageThrottle(UserRateThrottle):
    """Bounds reads of a run's compute cost per user, session and OAuth callers included, which
    the default personal-API-key throttles skip. Each read prices the run's sandbox sessions again."""

    scope = "task_run_compute_usage"
    rate = "120/minute"


class _SignalReportTaskThrottle(UserRateThrottle):
    """Rate-limits only signal-report task creation and sandbox warming on the shared endpoints.

    Report-started tasks run unbilled inference (the customer pays per PR), so their creation
    rate needs a per-user bound the generic create path doesn't; the per-report cap alone still
    allows sweeping every report on a team. Reading `request.data` here is safe — DRF caches it.
    """

    def allow_request(self, request: Request, view: APIView) -> bool:
        data = request.data
        if not isinstance(data, dict) or not _requests_signal_report_origin(data):
            return True
        self.num_requests = self.limit_for(request, view)
        return super().allow_request(request, view)

    def limit_for(self, request: Request, view: APIView) -> int | None:
        return self.num_requests


class _SignalReportTaskCreateThrottle(_SignalReportTaskThrottle):
    """Shares its scopes and its limit with the signals report actions run throttle.

    A run started from the inbox and one started from the API spend one per-user budget. The rate sets only
    the window; the number comes from the `signal-report-task-limits` flag payload on each request.
    """

    window: str

    def allow_request(self, request: Request, view: APIView) -> bool:
        if super().allow_request(request, view):
            return True
        # DRF checks every window before it refuses, so the view can name the one with the longest wait.
        refusing = getattr(request, _REPORT_RUN_REFUSING_THROTTLE_ATTR, None)
        if refusing is None or (self.wait() or 0) > (refusing.wait() or 0):
            setattr(request, _REPORT_RUN_REFUSING_THROTTLE_ATTR, self)
        return False

    def limit_for(self, request: Request, view: APIView) -> int | None:
        from products.signals.backend.facade.report_task_limits import (  # noqa: PLC0415 — cross-product read kept off the api import path
            ReportTaskRunWindow,
            resolve_report_task_run_limits,
        )

        team = getattr(view, "team", None)
        user_uuid = getattr(request.user, "uuid", None)
        limits = resolve_report_task_run_limits(
            user_uuid=str(user_uuid) if user_uuid else None,
            team_id=getattr(team, "id", None),
            parent_team_id=getattr(team, "parent_team_id", None),
            organization_id=str(team.organization_id) if team is not None else None,
        )
        return limits.for_window(ReportTaskRunWindow(self.window))


class SignalReportTaskCreateBurstThrottle(_SignalReportTaskCreateThrottle):
    scope = "signal_report_task_create_burst"
    rate = "20/hour"
    window = "hour"


class SignalReportTaskCreateSustainedThrottle(_SignalReportTaskCreateThrottle):
    scope = "signal_report_task_create_day"
    rate = "50/day"
    window = "day"


class SignalReportTaskWarmBurstThrottle(_SignalReportTaskThrottle):
    scope = "signal_report_task_warm_burst"
    rate = "30/hour"


class SignalReportTaskWarmSustainedThrottle(_SignalReportTaskThrottle):
    scope = "signal_report_task_warm_day"
    rate = "120/day"


SANDBOX_AGENT_RUN_START_BUDGETS: tuple[tuple[str, Budget], ...] = (
    ("sandbox_agent_run_start_hour", Budget(burst=30, per_hour=30)),
    ("sandbox_agent_run_start_day", Budget(burst=100, per_hour=4)),
)


@extend_schema(tags=["tasks"])
def _with_first_message_model(data: Mapping[str, Any], *, team: Team, user: User) -> dict[str, Any]:
    """A copy of a new run's request data, on the model its first message asks for."""
    message = data.get("pending_user_message")
    if not isinstance(message, str):
        return dict(data)
    selection = RunModelSelection(
        runtime_adapter=data.get("runtime_adapter"),
        model=data.get("model"),
        reasoning_effort=data.get("reasoning_effort"),
        initial_permission_mode=data.get("initial_permission_mode"),
    )
    switched = with_prompt_model_switch(message, selection, team=team, user=user)
    # Only the changed fields go back, so a field the request left out stays out.
    changes = {
        field: value for field, value in dataclasses.asdict(switched).items() if getattr(selection, field) != value
    }
    return {**data, **changes}


class TaskViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """
    API for managing tasks within a project. Tasks represent units of work to be performed by an agent.
    """

    authentication_classes = [
        SessionAuthentication,
        PersonalAPIKeyAuthentication,
        OAuthAccessTokenAuthentication,
    ]
    permission_classes = [IsAuthenticated, APIScopePermission]
    scope_object = "task"
    pagination_class = TasksPagination
    lookup_value_regex = UUID_LOOKUP_REGEX
    # Fallback for drf-spectacular introspection only; every action declares its own
    # request/response schema via @validated_request / @extend_schema.
    serializer_class = TaskSerializer

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, tasks_facade.GitHubApiResumeUnavailable):
            return Response(
                TaskRunErrorResponseSerializer({"error": str(exc)}).data,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Retry-After": "1"},
            )
        return super().handle_exception(exc)

    def initial(self, request: Request, *args: object, **kwargs: object) -> None:
        super().initial(request, *args, **kwargs)
        task_id = self.kwargs.get("pk")
        if task_id is not None:
            _ensure_scout_trial_visible(request, self.team_id, task_id)

    def get_throttles(self) -> list[BaseThrottle]:
        throttles = super().get_throttles()
        action = getattr(self, "action", None)
        if action == "create":
            throttles += [SignalReportTaskCreateBurstThrottle(), SignalReportTaskCreateSustainedThrottle()]
        elif action == "warm":
            throttles += [SignalReportTaskWarmBurstThrottle(), SignalReportTaskWarmSustainedThrottle()]
        return throttles

    def throttled(self, request: Request, wait: float) -> NoReturn:
        refusing = getattr(request, _REPORT_RUN_REFUSING_THROTTLE_ATTR, None)
        if refusing is not None:
            from products.signals.backend.facade.report_task_limits import (  # noqa: PLC0415 — cross-product read kept off the api import path
                ReportTaskRunWindow,
                report_task_run_refused,
            )

            detail = report_task_run_refused(ReportTaskRunWindow(refusing.window), refusing.num_requests)
            raise Throttled(wait=wait, detail=detail)
        super().throttled(request, wait)

    def _user_id(self) -> int | None:
        return getattr(self.request.user, "id", None)

    def _sandbox_bound_task_id(self, request, task_id: str) -> UUID:
        authenticator = request.successful_authenticator
        if not isinstance(authenticator, OAuthAccessTokenAuthentication):
            raise PermissionDenied("Task comments are available only to the current task agent.")
        application = authenticator.access_token.application
        if application is None or application.client_id not in SANDBOX_OAUTH_APP_CLIENT_IDS:
            raise PermissionDenied("Task comments are available only to the current task agent.")
        try:
            parsed_task_id = UUID(task_id)
        except ValueError:
            raise NotFound()
        if authenticator.access_token.sandbox_task_id is None:
            raise PermissionDenied("This task uses a legacy sandbox token. Restart the task to read its comments.")
        if authenticator.access_token.sandbox_task_id != parsed_task_id:
            raise NotFound()
        return parsed_task_id

    def _write_serializer(
        self,
        data,
        *,
        partial: bool = False,
        serializer_class: type[TaskWriteSerializer] = TaskWriteSerializer,
        instance=None,
    ) -> TaskWriteSerializer:
        serializer = serializer_class(
            instance=instance,
            data=data,
            partial=partial,
            context={"team": self.team, "team_id": self.team.id, "request": self.request},
        )
        serializer.is_valid(raise_exception=True)
        return serializer

    @validated_request(
        query_serializer=TaskListQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=TaskListItemSerializer,
                description="List of full task rows by default, or basic rows with description_preview when basic=true.",
            ),
        },
        summary="List tasks",
        description="Get a list of tasks for the current project, with optional filtering by origin product, stage, organization, repository, created_by, and the workflow (hog_flow_id) that created the task. By default, each row includes description. Pass basic=true for a summary row that omits description and includes description_preview, its first 1000 characters. Use the search parameter to match description text server-side.",
    )
    def list(self, request, *args, **kwargs):
        basic = getattr(request, "validated_query_data", {}).get("basic", False)
        filters = {key: request.query_params.get(key) for key in request.query_params}
        filters["internal"] = getattr(request, "validated_query_data", {}).get("internal")
        filters["archived"] = getattr(request, "validated_query_data", {}).get("archived")
        filters["channel"] = getattr(request, "validated_query_data", {}).get("channel")
        filters["hog_flow_id"] = getattr(request, "validated_query_data", {}).get("hog_flow_id")
        filters["sources"] = getattr(request, "validated_query_data", {}).get("sources")
        # Staff can opt into seeing every team task; re-check server-side so a client can't
        # forge the flag to bypass the per-user visibility gate.
        all_team_tasks = bool(getattr(request, "validated_query_data", {}).get("all_team_tasks"))
        bypass_visibility = all_team_tasks and _can_bypass_visibility(request, self.team_id)
        tasks = tasks_facade._list_tasks_queryset(
            self.team_id, self._user_id(), filters=filters, bypass_visibility=bypass_visibility, basic=basic
        ).exclude(id__in=_hidden_scout_trial_task_ids(request, self.team_id))
        page = self.paginate_queryset(tasks)
        assert page is not None, "TaskViewSet list requires an active paginator"
        if any(task.is_scout_experiment for task in page):
            tag_queries(is_scout_experiment=True)
        # Description bodies dominate the list payload. A summary surface asks for basic=true
        # and gets the smaller rows without them.
        serializer_class = TaskBasicSerializer if basic else TaskSerializer
        return self.get_paginated_response(
            serializer_class(
                tasks_facade._tasks_to_dtos(
                    page,
                    self.team_id,
                    user_id=self._user_id(),
                    analytics_context_reader=run_context.analytics_context_reader(
                        request=request, team_id=self.team_id
                    ),
                ),
                many=True,
            ).data
        )

    @validated_request(
        query_serializer=TaskSearchQuerySerializer,
        responses={200: OpenApiResponse(response=TaskSearchResultSerializer(many=True))},
        summary="Search tasks, pull requests, artifacts, and spaces",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="search",
        pagination_class=None,
        required_scopes=["task:read"],
    )
    def search(self, request, *args, **kwargs):
        query = request.validated_query_data["q"]
        limit = request.validated_query_data["limit"]
        results = tasks_facade.search_tasks(
            self.team_id,
            self._user_id(),
            query,
            limit=limit,
            bypass_visibility=_can_bypass_visibility(request, self.team_id),
            exclude_task_ids=_hidden_scout_trial_task_ids(request, self.team_id),
        )
        return Response(TaskSearchResultSerializer(results, many=True).data)

    @validated_request(
        query_serializer=TaskReviewQuerySerializer, responses={200: OpenApiResponse(response=TaskReviewSerializer)}
    )
    @action(detail=True, methods=["get"], required_scopes=["task:read"])
    def review(self, request, pk=None, **kwargs):
        task = tasks_facade.get_task_detail(
            pk,
            self.team_id,
            self._user_id(),
            analytics_context_reader=run_context.analytics_context_reader(request=request, team_id=self.team_id),
        )
        if task is None:
            raise NotFound()
        result = tasks_facade.task_review(
            self.team_id, str(task.id), request.user.id, request.validated_query_data["page"]
        )
        return Response(TaskReviewSerializer(result).data)

    @extend_schema(
        responses={200: OpenApiResponse(response=TaskSerializer, description="Task")},
        summary="Get task",
        description="Retrieve a single task by ID.",
    )
    def retrieve(self, request, pk=None, **kwargs):
        bypass_visibility = is_sandbox_agent_request(request, pk) or _can_bypass_visibility(request, self.team_id)
        task = tasks_facade.get_task_detail(
            pk,
            self.team_id,
            self._user_id(),
            bypass_visibility=bypass_visibility,
            analytics_context_reader=run_context.analytics_context_reader(request=request, team_id=self.team_id),
        )
        if task is None:
            raise NotFound()
        return Response(TaskSerializer(task).data)

    @extend_schema(
        operation_id="tasks_usage_retrieve",
        responses={200: TaskUsageResponseSerializer},
        summary="Get task usage",
        description="Return estimated model and cloud compute costs attributed to a task.",
    )
    @action(detail=True, methods=["get"], url_path="usage", required_scopes=["task:read"])
    def usage(self, request, pk=None, **kwargs):
        task = tasks_facade.get_task_detail(
            pk,
            self.team_id,
            self._user_id(),
            analytics_context_reader=run_context.analytics_context_reader(request=request, team_id=self.team_id),
        )
        if task is None or task.created_at is None:
            raise NotFound()
        try:
            usage = get_task_usage(team_id=self.team_id, task_id=task.id, task_created_at=task.created_at)
        except TaskTokenUsageUnavailable as error:
            raise TaskUsageUpstreamUnavailable() from error
        return Response(
            TaskUsageResponseSerializer(
                {
                    "token_cost_usd": usage.token_cost_usd,
                    "compute_cost_usd": usage.compute_cost_usd,
                    "total_cost_usd": usage.total_cost_usd,
                }
            ).data
        )

    @extend_schema(operation_id="tasks_artifacts_list", responses=TaskArtifactsResponseSerializer)
    @action(detail=True, methods=["get"], url_path="artifacts", required_scopes=["task:read"])
    def artifacts(self, request, pk=None, **kwargs):
        task_id = self._sandbox_bound_task_id(request, pk)
        data = TaskArtifactsResponseSerializer(
            {"artifacts": tasks_facade.list_task_artifacts(team_id=self.team_id, task_id=task_id)}
        ).data
        return Response(data)

    @extend_schema(
        operation_id="tasks_comments_list",
        parameters=[TaskCommentsQuerySerializer],
        responses=TaskCommentsResponseSerializer,
    )
    @action(detail=True, methods=["get"], url_path="comments", required_scopes=["comment:read"])
    def comments(self, request, pk=None, **kwargs):
        params = TaskCommentsQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        task_id = self._sandbox_bound_task_id(request, pk)
        try:
            page = tasks_facade.list_task_comments(
                team_id=self.team_id,
                task_id=task_id,
                user_id=self._user_id(),
                artifact_id=params.validated_data.get("artifact_id"),
                include_resolved=params.validated_data["include_resolved"],
                limit=params.validated_data["limit"],
                cursor=params.validated_data.get("cursor"),
            )
        except ValueError:
            raise ValidationError({"cursor": "Invalid cursor."}) from None
        data = TaskCommentsResponseSerializer(page).data
        return Response(data)

    @extend_schema(
        operation_id="tasks_comments_retrieve",
        parameters=[OpenApiParameter("root_comment_id", UUID, OpenApiParameter.PATH), TaskCommentDetailQuerySerializer],
        responses=TaskCommentDetailSerializer,
    )
    @action(
        detail=True, methods=["get"], url_path=r"comments/(?P<root_comment_id>[^/.]+)", required_scopes=["comment:read"]
    )
    def comment(self, request, pk=None, root_comment_id=None, **kwargs):
        params = TaskCommentDetailQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        task_id = self._sandbox_bound_task_id(request, pk)
        try:
            parsed_comment_id = UUID(root_comment_id)
        except (TypeError, ValueError):
            raise NotFound()
        try:
            comment = tasks_facade.retrieve_task_comment(
                team_id=self.team_id,
                task_id=task_id,
                user_id=self._user_id(),
                comment_id=parsed_comment_id,
                limit=params.validated_data["limit"],
                cursor=params.validated_data.get("cursor"),
                content_comment_id=params.validated_data.get("comment_id"),
                content_offset=params.validated_data["content_offset"],
            )
        except ValueError:
            raise ValidationError({"cursor": "Invalid cursor."}) from None
        if comment is None:
            raise NotFound()
        data = TaskCommentDetailSerializer(comment).data
        return Response(data)

    @extend_schema(
        request=TaskCreateSerializer,
        parameters=[
            OpenApiParameter(
                "X-PostHog-Warm-Retry",
                str,
                OpenApiParameter.HEADER,
                description="Retry token from a warm_run_activation_unavailable response; prevents creating a replacement run.",
            ),
            OpenApiParameter(
                TASK_CLIENT_PROVENANCE_HEADER,
                str,
                OpenApiParameter.HEADER,
                enum=tasks_facade.TaskClientProvenance.values,
                description="First-party client creating the task. Accepted only with an interactive PostHog OAuth grant.",
            ),
        ],
        responses={
            200: OpenApiResponse(
                response=TaskCreateResponseSerializer,
                description="The request repeated an idempotency key with the same body. This is the task the first request created. If that request asked for a run that never started, this one starts it.",
            ),
            201: TaskCreateResponseSerializer,
            409: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="The idempotency key belongs to a task that a different request created (code `idempotency_key_reused`)",
            ),
            402: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description=(
                    "The organization is on a Self-driving free trial, so a report implementation opens no "
                    "pull request (code `self_driving_free_trial`), or the organization reached its "
                    "self-driving pull request limit"
                ),
            ),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description=(
                    "Agent-started runs are limited to the internal project. A task sandbox can start a run only "
                    "for the person who created its task (code `no_actor`), and a run that a sandbox started "
                    "cannot start more runs (code `nested`). "
                    "Immediate runs also require PostHog Desktop access."
                ),
            ),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description=(
                    "Organization reached its PostHog Desktop usage limit, the signal report reached its "
                    "task limit (code `signal_report_task_cap`), or the per-user creation rate limit fired. "
                    "A task sandbox gets code `agent_run_fanout_cap` when its run started its maximum number "
                    "of runs, or code `agent_run_rate_limited` when its user starts runs too fast"
                ),
            ),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description=(
                    "PostHog Desktop access could not be verified, or warm run activation is unavailable "
                    "(code `warm_run_activation_unavailable`). After confirmed nondelivery, a retry_token permits "
                    "retrying the same run and message with X-PostHog-Warm-Retry. Web retries for up to 20 seconds."
                ),
            ),
        },
    )
    def create(self, request, **kwargs):
        replay_request = idempotent_request(self._user_id(), request.data)
        replayed: tasks_contracts.TaskDetailDTO | None = None
        if replay_request is not None:
            try:
                replayed = tasks_facade.find_task_for_idempotency_key(
                    self.team_id, self._user_id(), replay_request.key, replay_request.fingerprint
                )
            except tasks_facade.IdempotencyKeyReused:
                return self._idempotency_key_reused_response()
            if replayed is not None and not (replayed.latest_run is None and asks_for_run(request.data)):
                return Response(TaskSerializer(replayed).data)
        serializer = self._write_serializer(request.data, serializer_class=TaskCreateSerializer)
        validated_data = dict(serializer.validated_data)
        validated_data["state"] = {"created_on_mobile": request.headers.get("X-PostHog-Client-Platform") == "mobile"}
        start_run = validated_data.pop("start_run", False)
        run_data = validated_data.pop("run_data", {})
        origin_product = validated_data.get("origin_product", tasks_facade.TaskOriginProduct.USER_CREATED)
        relationship = serializer.validated_data.get("signal_report_task_relationship")

        sandbox_starter: tasks_contracts.SandboxRunStarter | None = None
        if start_run and is_sandbox_origin_request(request):
            sandbox_starter_or_response = self._sandbox_run_starter(request, endpoint="create")
            if isinstance(sandbox_starter_or_response, Response):
                return sandbox_starter_or_response
            sandbox_starter = sandbox_starter_or_response
        if start_run and not self._agent_run_enabled(request):
            return _agent_run_disabled_response()

        # A create that carries warm-reuse hints can activate an idling sandbox in place, which starts
        # the agent without the client ever calling the run endpoint — so the gates that endpoint puts
        # in front of a cloud run have to be applied here too. Without this, a warm booted while the
        # caller was entitled still runs after Desktop access or the usage limit turns against them.
        # Scoped to warmable origins, which is what a warm can ever be reused for. The repo-less Inbox
        # discussion is one of them and stays code-access exempt below, matching how the warm endpoint gates.
        # `origin_product` is optional on the wire; `create_task` defaults it the same way.
        can_activate_warm_run = (
            "branch" in validated_data
            and origin_product in WARMABLE_ORIGIN_PRODUCTS
            and not uses_public_create(validated_data)
        )
        # An agent run never activates a warm run (see `run_task`), so only a create without a run is refused.
        if can_activate_warm_run and not start_run and is_sandbox_origin_request(request):
            return _sandbox_run_disabled_response()
        if start_run or can_activate_warm_run:
            is_code_access_exempt = (
                origin_product == tasks_facade.TaskOriginProduct.SIGNAL_REPORT
                and validated_data.get("signal_report") is not None
                and relationship not in (None, "implementation")
                and validated_data.get("repository") is None
                and not validated_data.get("repositories")
                and validated_data.get("github_integration") is None
                and validated_data.get("github_user_integration") is None
            )
            if not is_code_access_exempt and (
                access_response := code_access_required_response(
                    request, self.organization, origin_product=origin_product
                )
            ):
                return access_response
            if limit_response := usage_limit_response(request.user, self.team_id):
                return limit_response
        if sandbox_starter is not None:
            if limit_response := self._reserve_sandbox_agent_run(request, sandbox_starter, endpoint="create"):
                return limit_response
            run_data = {**run_data, **self._sandbox_run_data(sandbox_starter)}

        discussion_question = validated_data.pop("signal_report_discussion_question", None)

        # Inbox "Discuss" runs repo-less so the generally-available Inbox never 403s a caller the
        # Desktop gate refuses. An entitled caller gets the shape a normal cloud task has instead: a
        # resolved repository and the team's GitHub credential, so the sandbox can clone a private
        # repository and update the report's PR. Only the request layer can evaluate the gate, so it
        # runs here and the outcome travels into the facade. A resolution error (503) counts as
        # refused, which keeps the discussion starting repo-less.
        code_access_allowed = False
        if (
            relationship not in (None, "implementation")
            and validated_data.get("signal_report") is not None
            and validated_data.get("origin_product") == tasks_facade.TaskOriginProduct.SIGNAL_REPORT
        ):
            code_access_allowed = code_access_required_response(request, self.organization) is None

        from products.signals.backend.facade.api import (  # noqa: PLC0415 — keeps the signals stack off this module's import path
            ReportTaskCapExceeded,
        )

        run_started = False
        try:
            run_error = None
            if start_run:
                create_result = (
                    tasks_facade.start_missing_first_run(
                        self.team_id, self._user_id(), task=replayed, run_data=run_data
                    )
                    if replayed is not None
                    else tasks_facade.create_task_and_run(
                        self.team_id,
                        self._user_id(),
                        validated_data=validated_data,
                        run_data=run_data,
                        client_provenance=get_task_client_provenance(request),
                        code_access_allowed=code_access_allowed,
                    )
                )
                if create_result.error is not None:
                    return self._task_error_response(create_result.error)
                assert create_result.task is not None
                task = create_result.task
                run_error = create_result.run_error
                run_started = not run_error
            else:
                if (
                    origin_product == tasks_facade.TaskOriginProduct.POSTHOG_AI
                    and validated_data.get("runtime") != tasks_facade.TaskRuntime.PI
                ):
                    # Before warm matching, so a sandbox booted on the picked model is not reused for another.
                    validated_data = _with_first_message_model(
                        validated_data, team=self.team, user=cast(User, request.user)
                    )
                task = tasks_facade.create_task(
                    self.team_id,
                    self._user_id(),
                    validated_data=validated_data,
                    client_provenance=get_task_client_provenance(request),
                    code_access_allowed=code_access_allowed,
                    **(
                        {"warm_retry_token": request.headers["X-PostHog-Warm-Retry"]}
                        if "X-PostHog-Warm-Retry" in request.headers
                        else {}
                    ),
                )
        except ComputeBillingLimitExceeded as error:
            return compute_quota_limit_response(error.reason)
        except ReportTaskCapExceeded as error:
            return self._report_task_cap_response(error.detail)
        except tasks_facade.ActiveSessionCapRefused as error:
            return Response({"detail": error.detail, "code": error.code}, status=status.HTTP_400_BAD_REQUEST)
        except tasks_facade.WarmRunActivationUnavailable as error:
            return self._warm_activation_unavailable_response(error)
        except IntegrityError:
            replay_response = (
                self._idempotent_replay_response(
                    validated_data["idempotency_key"], validated_data["idempotency_fingerprint"]
                )
                if "idempotency_key" in validated_data
                else None
            )
            if replay_response is None:
                raise
            return replay_response
        finally:
            if sandbox_starter is not None:
                if run_started:
                    tasks_agent_run_starts.observe_sandbox_run_start(endpoint="create", outcome="started")
                else:
                    tasks_agent_run_starts.release_agent_run_slot(sandbox_starter.parent_run_id)
        self._forward_signals_discussion_note(request, task, relationship, discussion_question)
        response_data = TaskSerializer(task).data
        if run_error:
            response_data["run_error"] = run_error
        return Response(response_data, status=status.HTTP_200_OK if replayed is not None else status.HTTP_201_CREATED)

    def _idempotency_key_reused_response(self) -> Response:
        return Response(
            TaskRunErrorResponseSerializer(
                {
                    "type": "idempotency_error",
                    "code": "idempotency_key_reused",
                    "error": "This idempotency key was used for a different request.",
                }
            ).data,
            status=status.HTTP_409_CONFLICT,
        )

    def _idempotent_replay_response(self, key: str, fingerprint: str) -> Response | None:
        try:
            existing = tasks_facade.find_task_for_idempotency_key(self.team_id, self._user_id(), key, fingerprint)
        except tasks_facade.IdempotencyKeyReused:
            return self._idempotency_key_reused_response()
        return Response(TaskSerializer(existing).data) if existing is not None else None

    def _warm_activation_unavailable_response(self, error: tasks_facade.WarmRunActivationUnavailable) -> Response:
        return Response(
            TaskRunErrorResponseSerializer(
                {
                    "code": error.code,
                    "error": str(error),
                    **({"retry_token": error.retry_token} if error.retry_token else {}),
                }
            ).data,
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    def _one_shot_analysis_response(self, task_id: str) -> Response | None:
        """Refuse to add runs to a server-created analysis task; see the facade reader."""
        if not tasks_facade.task_is_one_shot_analysis(task_id, self.team_id):
            return None
        return Response(
            {"error": "An analysis task runs once. Start a new analysis instead."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def _report_task_cap_response(self, detail: str) -> Response:
        """429 for a report that has spent its task allowance, on both create and run.

        `code` distinguishes this from the compute-quota 429 for frontend handling.
        """
        return Response(
            TaskRunErrorResponseSerializer(
                {"type": "rate_limit", "code": "signal_report_task_cap", "error": detail}
            ).data,
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    def _forward_signals_discussion_note(
        self,
        request,
        task: tasks_contracts.TaskDetailDTO,
        relationship: str | None,
        question: str | None,
    ) -> None:
        """Hand an inbox "Discuss" question to Signals, which leaves it as a note for the report's scout.

        Lives here rather than in the facade because the note write is gated on authorization creating
        the task doesn't require, and that gate reads the credential off the request — which the facade,
        shared with Celery and CLI callers, deliberately never sees.
        """
        if task.origin_product != tasks_facade.TaskOriginProduct.SIGNAL_REPORT or not task.signal_report:
            return

        from products.signals.backend.facade.api import (  # noqa: PLC0415 — keeps the signals stack off this module's import path
            forward_report_discussion_note,
        )

        authenticator = getattr(request, "successful_authenticator", None)
        forward_report_discussion_note(
            team=self.team,
            report_id=str(task.signal_report),
            relationship=relationship,
            text=task.description or "",
            question=question,
            user_id=self._user_id(),
            scoped_team_ids=get_authenticator_scoped_team_ids(authenticator),
            api_scopes=get_authenticator_scopes(authenticator),
        )

    @extend_schema(request=TaskWriteSerializer, responses={200: TaskSerializer})
    def update(self, request, pk=None, **kwargs):
        return self.partial_update(request, pk=pk, **kwargs)

    @extend_schema(request=TaskWriteSerializer, responses={200: TaskSerializer})
    def partial_update(self, request: Request, pk: str, **kwargs: Any) -> Response:
        authenticator = request.successful_authenticator
        if (
            "channel" in request.data
            and isinstance(authenticator, OAuthAccessTokenAuthentication)
            and authenticator.access_token.sandbox_task_id is not None
        ):
            raise PermissionDenied("Task agents cannot move tasks between channels.")
        if is_sandbox_origin_request(request) and any(field in request.data for field in _TASK_REPOSITORY_FIELDS):
            raise PermissionDenied(
                "Task sandboxes cannot change a task's repositories or its GitHub or GitLab connection"
            )
        if not tasks_facade.task_visible(pk, self.team_id, self._user_id(), for_control=True):
            raise NotFound()
        current = tasks_facade.get_task_repository_state(pk, self.team_id, self._user_id())
        if current is None:
            raise NotFound()
        serializer = self._write_serializer(request.data, partial=True, instance=current)
        task = tasks_facade.update_task(
            pk,
            self.team_id,
            self._user_id(),
            validated_data=dict(serializer.validated_data),
            expected_repository_state=(
                current.repository,
                current.repositories,
                current.github_integration,
                current.github_user_integration,
                current.repository_integration,
            ),
        )
        if task is None:
            raise NotFound()
        return Response(TaskSerializer(task).data)

    @extend_schema(responses={204: None})
    def destroy(self, request, pk=None, **kwargs):
        if not tasks_facade.soft_delete_task(pk, self.team_id, self._user_id()):
            raise NotFound()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        responses={
            200: OpenApiResponse(
                response=TaskRepositoriesResponseSerializer,
                description="Distinct repositories used by tasks in the current project.",
            ),
        },
        summary="List distinct task repositories",
        description="Return the set of repositories referenced by non-deleted, non-internal tasks in the current project. Used to populate repository filter pickers without being constrained by task list pagination.",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="repositories",
        required_scopes=["task:read"],
        pagination_class=None,
        filter_backends=[],
    )
    def repositories(self, request, **kwargs):
        repositories = tasks_facade.list_task_repositories(
            self.team_id, self._user_id(), exclude_task_ids=_hidden_scout_trial_task_ids(request, self.team_id)
        )
        serializer = TaskRepositoriesResponseSerializer({"repositories": repositories})
        return Response(serializer.data)

    @extend_schema(
        responses={200: TaskSourcesResponseSerializer},
        summary="List task sources",
        description=(
            "Return the distinct sources of the requester's own non-archived tasks, in the words of the "
            "task list `sources` filter. Used to populate a source filter picker without being constrained "
            "by task list pagination."
        ),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="sources",
        required_scopes=["task:read"],
        pagination_class=None,
        filter_backends=[],
    )
    def sources(self, request, **kwargs):
        user_id = self._user_id()
        if user_id is None:
            raise NotFound()
        sources = tasks_facade.list_task_sources(
            self.team_id, user_id, exclude_task_ids=_hidden_scout_trial_task_ids(request, self.team_id)
        )
        return Response(TaskSourcesResponseSerializer({"sources": sources}).data)

    @extend_schema(
        responses={200: PinnedTaskIdsResponseSerializer},
        summary="List pinned tasks",
        description="Return the visible tasks pinned by the requester in the current project.",
    )
    @action(detail=False, methods=["get"], url_path="pinned", required_scopes=["task:read"])
    def pinned(self, request, **kwargs):
        user_id = self._user_id()
        if user_id is None:
            raise NotFound()
        return Response(
            PinnedTaskIdsResponseSerializer(
                {
                    "task_ids": tasks_facade.list_pinned_task_ids(
                        self.team_id, user_id, exclude_task_ids=_hidden_scout_trial_task_ids(request, self.team_id)
                    )
                }
            ).data
        )

    @extend_schema(
        responses={200: ModelCatalogueResponseSerializer},
        summary="List available models",
        description=(
            "Return the models a task run may use, with the reasoning efforts each one supports. "
            "Derived from the live LLM gateway catalogue, so a newly released model appears without a client change. "
            "An empty list means the gateway is unreachable — clients should fall back to their own default rather "
            "than treating it as 'no models exist'. "
            "Each model is marked with whether the project's plan allows it."
        ),
    )
    @action(detail=False, methods=["get"], url_path="models", required_scopes=["task:read"])
    def models(self, request, **kwargs):
        plan_pin = FREE_TIER_PIN_KEY if posthog_code_plan(self.team) == "free" else TASK_RUN_GATEWAY_PRODUCT
        choices = plan_model_choices(TASK_RUN_GATEWAY_PRODUCT, plan_pin)
        return Response(ModelCatalogueResponseSerializer({"models": choices}).data)

    @extend_schema(request=TaskPinRequestSerializer, responses={200: TaskPinResponseSerializer})
    @action(detail=True, methods=["post"], url_path="pin", required_scopes=["task:write"])
    @validated_request(request_serializer=TaskPinRequestSerializer)
    def pin(self, request, pk=None, **kwargs):
        user_id = self._user_id()
        if user_id is None:
            raise NotFound()
        pinned = tasks_facade.set_task_pinned(pk, self.team_id, user_id, pinned=request.validated_data["pinned"])
        if pinned is None:
            raise NotFound()
        return Response({"task_id": pk, "pinned": pinned})

    @extend_schema(
        request=TaskHandoffRequestSerializer,
        responses={
            200: TaskSerializer,
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="Only a user may hand off a task.",
            ),
        },
        summary="Hand a task off to a colleague",
        description=(
            "Transfer ownership of a task to another member of the project: they take over driving it "
            "(steering, archiving, running), and future runs resolve GitHub authorship and notification "
            "recipients from them. Only the task's current owner can hand it off. Every run must be "
            "finished or canceled, and every sandbox must be shut down first. A task in a private space "
            "moves into the recipient's private space; a task in a shared space stays there."
        ),
    )
    @action(detail=True, methods=["post"], url_path="handoff", required_scopes=["task:write"])
    @validated_request(request_serializer=TaskHandoffRequestSerializer)
    def handoff(self, request, pk=None, **kwargs):
        if is_sandbox_oauth_request(request) or is_mcp_built_in_agent_oauth_request(request):
            raise PermissionDenied("Only a user can hand off a task. Sign in to continue.")
        user_id = self._user_id()
        if user_id is None:
            raise NotFound()
        try:
            task = tasks_facade.handoff_task(pk, self.team_id, user_id, target_user_id=request.validated_data["user"])
        except tasks_facade.TaskHandoffError as e:
            raise ValidationError({"user": str(e)}) from e
        if task is None:
            raise NotFound()
        return Response(TaskSerializer(task).data)

    @extend_schema(
        request=None,
        responses={
            200: TaskSerializer,
            400: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Closing is not available for this task yet."
            ),
            403: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Only a user may close a task."),
            404: OpenApiResponse(description="Task not found"),
            409: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="The task is not idle."),
        },
        summary="Close a task",
        description=(
            "Mark an idle task as done. A done task refuses new runs and follow-up messages, so start a new task "
            "to keep working on it."
        ),
    )
    @action(detail=True, methods=["post"], url_path="close", required_scopes=["task:write"])
    def close(self, request, pk=None, **kwargs):
        if is_sandbox_oauth_request(request) or is_mcp_built_in_agent_oauth_request(request):
            raise PermissionDenied("Only a user can close a task. Sign in to continue.")
        user_id = self._user_id()
        if user_id is None:
            raise NotFound()
        outcome = tasks_facade.close_task(pk, self.team_id, user_id)
        if outcome == "not_found":
            raise NotFound()
        if outcome == "not_enabled":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Closing isn't available for this task yet."}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "not_idle":
            return Response(
                TaskRunErrorResponseSerializer(
                    {"error": "Only an idle task can be closed. Wait for the current run to finish."}
                ).data,
                status=status.HTTP_409_CONFLICT,
            )
        task = tasks_facade.get_task_detail(pk, self.team_id, user_id)
        if task is None:
            raise NotFound()
        return Response(TaskSerializer(task).data)

    @extend_schema(
        responses={
            200: OpenApiResponse(
                response=WizardCloudRunSerializer,
                description="The team's active onboarding wizard cloud run.",
            ),
            204: OpenApiResponse(description="No active onboarding wizard cloud run for this project."),
        },
        summary="Get the team's active onboarding wizard cloud run",
        description=(
            "Returns the most recent onboarding wizard cloud run for the current project when it is "
            "still running (or completed within the last day), so the setup-progress FAB can rehydrate "
            "after a drop-flow signup that started the run server-side. Returns 204 when there is none."
        ),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="active_wizard_run",
        required_scopes=["task:read"],
        pagination_class=None,
        filter_backends=[],
    )
    def active_wizard_run(self, request, **kwargs):
        run = tasks_facade.get_active_wizard_cloud_run(self.team_id)
        if run is None:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(WizardCloudRunSerializer(run).data)

    @validated_request(
        request_serializer=TaskSummariesRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskSummarySerializer(many=True),
                description="Summary fields for the requested tasks",
            ),
        },
        summary="Fetch task summaries by ID",
        description=(
            "Returns summary for the requested tasks, including the creator ID and the latest run's "
            "ID, status, and environment."
        ),
        parameters=[
            OpenApiParameter(
                name="limit",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Page size for the paginated response.",
            ),
            OpenApiParameter(
                name="offset",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Offset into the result set for pagination.",
            ),
        ],
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="summaries",
        required_scopes=["task:read"],
        filter_backends=[],
    )
    def summaries(self, request, **kwargs):
        ids = request.validated_data["ids"]
        paginator = cast(PrecountedLimitOffsetPagination, self.paginator)
        limit = paginator.get_limit(request)
        offset = paginator.get_offset(request)
        summaries, count = tasks_facade.get_task_summaries(
            self.team_id,
            self._user_id(),
            ids=ids,
            limit=limit,
            offset=offset,
            exclude_task_ids=_hidden_scout_trial_task_ids(request, self.team_id),
            analytics_context_reader=run_context.analytics_context_reader(request=request, team_id=self.team_id),
        )
        paginator.set_count(count)
        page = self.paginate_queryset(summaries)
        if page is not None:
            return self.get_paginated_response(TaskSummarySerializer(page, many=True).data)
        return Response(TaskSummarySerializer(summaries, many=True).data)

    @validated_request(
        request_serializer=TaskPullRequestTitlesRequestSerializer,
        responses={200: OpenApiResponse(response=TaskPullRequestTitlesSerializer)},
        summary="Fetch pull request titles for tasks",
        description="Returns the GitHub titles of the pull requests that the latest run of each task opened.",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="pull_request_titles",
        pagination_class=None,
        required_scopes=["task:read"],
        filter_backends=[],
    )
    def pull_request_titles(self, request, **kwargs):
        titles = tasks_facade.get_pull_request_titles(self.team_id, request.user.id, request.validated_data["ids"])
        return Response(TaskPullRequestTitlesSerializer({"titles": titles}).data)

    @validated_request(
        query_serializer=RepositoryReadinessQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=RepositoryReadinessResponseSerializer,
                description="Repository readiness status",
            ),
        },
        summary="Get repository readiness",
        description="Get autonomy readiness details for a specific repository in the current project.",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="repository_readiness",
        required_scopes=["task:read"],
    )
    def repository_readiness(self, request, **kwargs):
        repository = request.validated_query_data["repository"]
        window_days = request.validated_query_data["window_days"]
        refresh = request.validated_query_data["refresh"]

        result = tasks_facade.compute_repository_readiness(
            self.team_id,
            repository=repository,
            window_days=window_days,
            refresh=refresh,
        )
        return Response(result)

    @validated_request(
        query_serializer=SlackThreadContextQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=SlackThreadContextResponseSerializer,
                description="Task, runs, and Temporal workflow handles for the Slack thread.",
            ),
            400: OpenApiResponse(description="Malformed Slack URL or unparseable thread identifiers."),
            403: OpenApiResponse(description="Endpoint is gated to PostHog-internal debugging."),
            404: OpenApiResponse(description="No SlackThreadTaskMapping exists for the parsed (channel, thread_ts)."),
        },
        summary="Resolve a Slack thread to its task, runs, and Temporal workflows",
        description=(
            "PostHog-internal debug tool. Resolves a Slack permalink to the linked task, its runs, "
            "the task-processing and mention-dispatch Temporal workflow ids/URLs, and run log API URLs."
        ),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="slack_thread_context",
        required_scopes=["task:read"],
        pagination_class=None,
        filter_backends=[],
    )
    def slack_thread_context(self, request, **kwargs):
        if not _is_internal_debug_team(self.team_id):
            return Response(
                {"detail": "slack-thread-context is restricted to PostHog-internal debugging."},
                status=status.HTTP_403_FORBIDDEN,
            )
        url = request.validated_query_data["url"]
        parsed = _parse_slack_thread_url(url)
        if parsed is None:
            return Response(
                {"detail": "Could not parse channel/thread_ts from the provided Slack URL.", "url": url},
                status=status.HTTP_400_BAD_REQUEST,
            )
        channel, thread_ts = parsed
        result = tasks_facade.resolve_slack_thread_context(
            self.team_id,
            self._user_id(),
            channel=channel,
            thread_ts=thread_ts,
            url=url,
            build_url=request.build_absolute_uri,
        )
        if result.outcome == "no_mapping" and (thread := result.no_mapping_thread) is not None:
            return Response(
                {"detail": "no_mapping", "thread": SlackThreadContextThreadSerializer(thread).data},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = SlackThreadContextResponseSerializer(result.context)
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskStagedArtifactsPrepareUploadRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskStagedArtifactsPrepareUploadResponseSerializer,
                description="Prepared staged uploads for the requested artifacts",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid artifact payload"),
            404: OpenApiResponse(description="Task not found"),
        },
        summary="Prepare staged direct uploads for task attachments",
        description="Reserve S3 object keys for task attachments before creating a new run and return presigned POST forms for direct uploads.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="staged_artifacts/prepare_upload",
        required_scopes=["task:write"],
    )
    def staged_artifacts_prepare_upload(self, request, pk=None, **kwargs):
        result = tasks_facade.prepare_task_staged_artifacts(
            pk,
            self.team_id,
            self._user_id(),
            artifacts=request.validated_data["artifacts"],
            upload_expiration_seconds=tasks_facade.TASK_RUN_ARTIFACT_UPLOAD_EXPIRATION_SECONDS,
        )
        if result is None:
            raise NotFound()
        if result.error is not None:
            return Response(
                TaskRunErrorResponseSerializer({"error": result.error}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = TaskStagedArtifactsPrepareUploadResponseSerializer({"artifacts": result.artifacts})
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskStagedArtifactsFinalizeUploadRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskStagedArtifactsFinalizeUploadResponseSerializer,
                description="Finalized staged artifacts available for the next task run",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid artifact payload"),
            404: OpenApiResponse(description="Task not found"),
        },
        summary="Finalize staged direct uploads for task attachments",
        description="Verify staged S3 uploads and cache their metadata so they can be attached to the next run created for this task.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="staged_artifacts/finalize_upload",
        required_scopes=["task:write"],
    )
    def staged_artifacts_finalize_upload(self, request, pk=None, **kwargs):
        result = tasks_facade.finalize_task_staged_artifacts(
            pk, self.team_id, self._user_id(), artifacts=request.validated_data["artifacts"]
        )
        if result is None:
            raise NotFound()
        if result.error is not None:
            return Response(
                TaskRunErrorResponseSerializer({"error": result.error}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = TaskStagedArtifactsFinalizeUploadResponseSerializer({"artifacts": result.artifacts})
        return Response(serializer.data)

    @extend_schema(
        request=TaskRunCreateRequestSchemaSerializer,
        parameters=[
            OpenApiParameter(
                "X-PostHog-Warm-Retry",
                str,
                OpenApiParameter.HEADER,
                description="Retry token from a warm_run_activation_unavailable response; prevents creating a replacement run.",
            )
        ],
    )
    @validated_request(
        request_serializer=TaskRunCreateRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunResponseSerializer,
                description="The refreshed task, plus the created run under the top-level `run` key",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid task run payload"),
            402: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description=(
                    "The organization is on a Self-driving free trial, so a report implementation opens no "
                    "pull request (code `self_driving_free_trial`)"
                ),
            ),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description=(
                    "PostHog Desktop access is required, or agent-started runs are "
                    "not enabled for this project. A task sandbox can start a run only for the person who created "
                    "its task (code `no_actor`), and a run that a sandbox started cannot start more runs "
                    "(code `nested`)."
                ),
            ),
            404: OpenApiResponse(description="Task not found"),
            409: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="The task is done, or it already has a run in progress",
            ),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description=(
                    "PostHog Desktop access could not be verified, or warm run activation is unavailable "
                    "(code `warm_run_activation_unavailable`). After confirmed nondelivery, a retry_token permits "
                    "retrying the same run and message with X-PostHog-Warm-Retry. Web retries for up to 20 seconds."
                ),
            ),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description=(
                    "Team is over its posthog_code usage limit, or the task's signal report has "
                    "reached its task limit (code `signal_report_task_cap`). A task sandbox gets code "
                    "`agent_run_fanout_cap` when its run started its maximum number of runs, or code "
                    "`agent_run_rate_limited` when its user starts runs too fast"
                ),
            ),
        },
        summary="Run task",
        description=(
            "Create a new task run and kick off the workflow. The response is the refreshed task "
            "with the created run under the top-level `run` key: read `run.id` for anything "
            "run-scoped, such as the run's stream and command endpoints. The top-level `id` is "
            "the task's, and `latest_run` mirrors `run` only as long as nothing newer starts — "
            "reading either of those as the created run is deprecated."
        ),
        include_serializer_context=True,
    )
    @action(detail=True, methods=["post"], url_path="run", required_scopes=["task:write"])
    def run(self, request: Request, pk: str, **kwargs: Any) -> Response:
        _reject_scout_trial_run_creation(str(pk), self.team_id)
        run_source = request.validated_data.get("run_source")
        if resume_id := request.validated_data.get("resume_from_run_id"):
            previous_source = tasks_facade.get_task_run_source(resume_id, pk, self.team_id)
            if previous_source == RunSource.AGENT:
                run_source = previous_source
        sandbox_starter: tasks_contracts.SandboxRunStarter | None = None
        if is_sandbox_origin_request(request):
            if resume_id:
                return _sandbox_run_disabled_response()
            sandbox_starter_or_response = self._sandbox_run_starter(request, endpoint="run", target_task_id=pk)
            if isinstance(sandbox_starter_or_response, Response):
                return sandbox_starter_or_response
            sandbox_starter = sandbox_starter_or_response
            run_source = RunSource.AGENT
        if run_source == RunSource.AGENT and not self._agent_run_enabled(request):
            return _agent_run_disabled_response()

        # Original order: 404 if the task isn't visible, then gate (always cloud) before the run.
        if not tasks_facade.task_visible(pk, self.team_id, self._user_id(), for_control=True):
            raise NotFound()
        if resume_id and not run_context.may_read_task_run_context(
            request=request, team_id=self.team_id, task_id=str(pk), run_id=str(resume_id)
        ):
            raise PermissionDenied("The analytics data in this task run is not available to you.")
        if one_shot_response := self._one_shot_analysis_response(str(pk)):
            return one_shot_response

        # The generally-available Inbox runs tasks through this endpoint too (report "Create PR" /
        # "Discuss", scout chat), so the Desktop policy applies only to tasks whose Inbox
        # entitlement the server can't verify. See task_exempt_from_code_access.
        if not tasks_facade.task_exempt_from_code_access(pk, self.team_id) and (
            access_response := code_access_required_response(request, self.organization, task_id=pk)
        ):
            return access_response
        if limit_response := usage_limit_response(request.user, self.team_id):
            return limit_response
        sandbox_run_data: dict = {}
        if sandbox_starter is not None:
            if limit_response := self._reserve_sandbox_agent_run(request, sandbox_starter, endpoint="run"):
                return limit_response
            sandbox_run_data = self._sandbox_run_data(sandbox_starter)

        from products.signals.backend.facade.api import (  # noqa: PLC0415 — keeps the signals stack off this module's import path
            ReportTaskCapExceeded,
        )

        validated_data = request.validated_data
        if validated_data.get("pending_user_message") and (
            (visible := tasks_facade.task_control_runtime_and_origin(pk, self.team_id, self._user_id())) is not None
            and visible.origin_product == tasks_facade.TaskOriginProduct.POSTHOG_AI
            and visible.runtime != tasks_facade.TaskRuntime.PI
        ):
            validated_data = _with_first_message_model(validated_data, team=self.team, user=cast(User, request.user))

        run_started = False
        try:
            result = tasks_facade.run_task(
                pk,
                self.team_id,
                self._user_id(),
                validated_data={
                    **validated_data,
                    **sandbox_run_data,
                    "client_platform": "mobile"
                    if request.headers.get("X-PostHog-Client-Platform") == "mobile"
                    else None,
                },
                warm_retry_token=request.headers.get("X-PostHog-Warm-Retry"),
            )
            run_started = result is not None and result.error is None and not result.run_error
        except tasks_facade.WarmRunActivationUnavailable as error:
            return self._warm_activation_unavailable_response(error)
        except ReportTaskCapExceeded as error:
            return self._report_task_cap_response(error.detail)
        finally:
            if sandbox_starter is not None:
                if run_started:
                    tasks_agent_run_starts.observe_sandbox_run_start(endpoint="run", outcome="started")
                else:
                    tasks_agent_run_starts.release_agent_run_slot(sandbox_starter.parent_run_id)
        if result is None:
            raise NotFound()
        if result.error is not None:
            return self._task_error_response(result.error)
        task = result.task
        if not result.run_error and result.run_id is not None:
            if request.headers.get("X-PostHog-Client-Platform") == "mobile":
                tasks_facade.record_task_mobile_pickup(task_id=str(pk), team_id=self.team_id, user_id=self._user_id())
            if request.validated_data.get("pending_user_message") or request.validated_data.get(
                "pending_user_artifact_ids"
            ):
                client = get_task_client_provenance(request)
                recorded_at = tasks_facade.record_task_client(task_id=str(pk), team_id=self.team_id, client=client)
                if task is not None and recorded_at is not None:
                    task = dataclasses.replace(task, last_client=client, last_client_at=recorded_at)
        response_data = TaskSerializer(task).data
        if result.run_error:
            response_data["run_error"] = result.run_error
        response_data["run"] = self._created_run_payload(result, response_data, task_id=pk)
        return Response(response_data)

    def _created_run_payload(self, result, response_data: dict, *, task_id) -> dict | None:
        """The run the ``run`` action created or activated, as a serialized run detail.

        Usually this is exactly the refreshed task's ``latest_run``, so reuse that payload
        (including its inherited-PR backfill). A concurrent run creation can race past it, in
        which case the run named by the facade is fetched directly.
        """
        if result.run_id is None:
            return None
        latest_run = response_data.get("latest_run")
        if latest_run and str(latest_run.get("id")) == str(result.run_id):
            return latest_run
        run = tasks_facade.get_task_run_detail(result.run_id, task_id, self.team_id, user_id=self._user_id())
        return TaskRunDetailSerializer(run).data if run is not None else None

    def _agent_run_enabled(self, request) -> bool:
        return _agent_run_enabled(request, self.team)

    def _sandbox_run_starter(
        self, request: Request, *, endpoint: str, target_task_id: str | None = None
    ) -> tasks_contracts.SandboxRunStarter | Response:
        """Resolve the run behind a sandbox credential, or the 403 that explains why it cannot start runs.

        The credential user must be the creator of that run's task, so the gates that follow run as that person.
        """
        token = get_oauth_access_token(request) if is_sandbox_oauth_request(request) else None
        sandbox_task_id = getattr(token, "sandbox_task_id", None)
        starter = tasks_agent_run_starts.resolve_sandbox_run_starter(
            self.team_id,
            sandbox_task_id=sandbox_task_id,
            token_id=getattr(token, "id", None),
            token_scopes=(getattr(token, "scope", None) or "").split(),
            user_id=self._user_id(),
            target_task_id=target_task_id,
        )
        if isinstance(starter, tasks_contracts.SandboxRunStartDenial):
            tasks_agent_run_starts.capture_sandbox_run_start_refused(
                self.team_id, sandbox_task_id=sandbox_task_id, reason=starter.value, endpoint=endpoint
            )
            tasks_agent_run_starts.observe_sandbox_run_start(endpoint=endpoint, outcome=starter.value)
            return _sandbox_run_start_denied_response(starter)
        return starter

    def _reserve_sandbox_agent_run(
        self, request, starter: tasks_contracts.SandboxRunStarter, *, endpoint: str
    ) -> Response | None:
        charged: list[tuple[str, Budget]] = []
        bucket_unavailable = False
        for scope, budget in SANDBOX_AGENT_RUN_START_BUDGETS:
            key = f"{scope}:{request.user.id}"
            decision = consume_token_bucket(key, budget)
            if isinstance(decision, BucketUnavailable) and not bucket_unavailable:
                bucket_unavailable = True
                tasks_agent_run_starts.observe_sandbox_run_start(endpoint=endpoint, outcome="bucket_unavailable")
            # Fail open when Redis cannot answer, because the fan-out cap below is the durable bound.
            if isinstance(decision, BucketDecision) and not decision.allowed:
                for charged_key, charged_budget in charged:
                    refund_token_bucket(charged_key, charged_budget)
                return self._refuse_sandbox_agent_run(
                    starter,
                    endpoint=endpoint,
                    code="agent_run_rate_limited",
                    detail="Task sandboxes started too many runs for this user. Try again later.",
                )
            charged.append((key, budget))
        if not tasks_agent_run_starts.reserve_agent_run_slot(starter.parent_run_id):
            return self._refuse_sandbox_agent_run(
                starter,
                endpoint=endpoint,
                code="agent_run_fanout_cap",
                detail=f"This run already started {tasks_agent_run_starts.AGENT_RUN_FANOUT_CAP} runs, "
                "which is the limit. A person must start more runs.",
            )
        return None

    def _refuse_sandbox_agent_run(
        self, starter: tasks_contracts.SandboxRunStarter, *, endpoint: str, code: str, detail: str
    ) -> Response:
        tasks_agent_run_starts.capture_sandbox_run_start_refused(
            self.team_id, sandbox_task_id=starter.parent_task_id, reason=code, endpoint=endpoint
        )
        tasks_agent_run_starts.observe_sandbox_run_start(endpoint=endpoint, outcome=code)
        return _agent_run_rate_limited_response(code, detail)

    @staticmethod
    def _sandbox_run_data(starter: tasks_contracts.SandboxRunStarter) -> dict[str, str]:
        # A sandbox-started run is always a background agent run. An interactive run is exempt from
        # the autonomous wall-clock cap, so a wedged child that keeps heartbeating could run forever.
        return {
            "run_source": RunSource.AGENT,
            "mode": "background",
            tasks_agent_run_starts.AGENT_PARENT_TASK_ID_STATE_KEY: str(starter.parent_task_id),
            tasks_agent_run_starts.AGENT_PARENT_RUN_ID_STATE_KEY: str(starter.parent_run_id),
        }

    def _warm_enabled(self, origin_product: str) -> bool:
        """Person + org level gate for the sandbox-warming feature. Fail-closed on any error.

        An origin in neither the ungated set nor the flag map cannot warm, which keeps the endpoint
        fail-closed for products that never opted in.
        """
        if origin_product in WARM_SANDBOX_UNGATED_ORIGIN_PRODUCTS:
            return True
        if origin_product == tasks_facade.TaskOriginProduct.POSTHOG_AI:
            return tasks_access.get_posthog_ai_access_decision(cast(User, self.request.user), self.organization).allowed
        flag = WARM_SANDBOX_FLAGS_BY_ORIGIN_PRODUCT.get(origin_product)
        if flag is None:
            return False
        user = self.request.user
        distinct_id = getattr(user, "distinct_id", None) or str(getattr(user, "uuid", ""))
        organization_id = str(getattr(self.team, "organization_id", "") or "")
        try:
            return bool(
                posthoganalytics.feature_enabled(
                    flag,
                    distinct_id,
                    groups={"organization": organization_id},
                    group_properties={"organization": {"id": organization_id}},
                    only_evaluate_locally=False,
                    send_feature_flag_events=False,
                )
            )
        except Exception:
            logger.exception("%s flag check failed; treating as disabled", flag)
            return False

    @validated_request(
        request_serializer=WarmTaskRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=WarmTaskResponseSerializer,
                description="Warm Run provisioned (`task_id`/`run_id` to activate on submit), or an empty body when the feature is off, capped, or the integration didn't resolve.",
            ),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="PostHog Desktop access is required"
            ),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Team is over its posthog_code usage limit"
            ),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access could not be verified",
            ),
        },
        summary="Warm a task sandbox",
        description=(
            "Warm a full idling Run for a cloud task while the user composes: boot a sandbox, "
            "clone the repo, check out the branch, and start the agent, then idle awaiting the first "
            "message. On submit the normal create+run path transparently reuses and activates this Run; "
            "abandoned warms are reaped by the Run's inactivity timeout. Best-effort: returns an empty "
            "body when the feature flag is off, the warm pool is full, or the GitHub integration doesn't "
            "belong to the team."
        ),
        include_serializer_context=True,
    )
    @action(detail=False, methods=["post"], url_path="warm", required_scopes=["task:write"])
    def warm(self, request, **kwargs):
        if is_sandbox_origin_request(request):
            return _sandbox_run_disabled_response()
        origin_product = request.validated_data["origin_product"]
        profile = public_profile_for_origin(origin_product)
        if profile is None or not self._warm_enabled(origin_product):
            return Response(status=status.HTTP_200_OK)

        # Every warmable origin's submit path gates on Desktop access too — POSTHOG_AI is not in
        # `task_exempt_from_code_access`, only the Inbox shapes are — so warming applies it flat. A
        # caller who can't run the task must not be able to provision a sandbox for it either.
        signal_report = request.validated_data.get("signal_report")
        code_access_allowed = False
        if origin_product == tasks_facade.TaskOriginProduct.SIGNAL_REPORT:
            code_access_allowed = code_access_required_response(request, self.organization) is None
        elif access_response := code_access_required_response(
            request, self.organization, origin_product=origin_product
        ):
            return access_response

        user_id = self._user_id()
        if user_id is None:
            return Response(status=status.HTTP_200_OK)

        if limit_response := usage_limit_response(request.user, self.team_id):
            return limit_response

        github_integration_id = request.validated_data.get("github_integration")
        if github_integration_id is not None:
            github_integration_id = tasks_facade.resolve_team_github_integration_id(self.team_id, github_integration_id)
            if github_integration_id is None:
                return Response(status=status.HTTP_200_OK)

        result = tasks_facade.warm_task_sandbox(
            self.team_id,
            user_id,
            repository=request.validated_data.get("repository"),
            repositories=request.validated_data.get("repositories"),
            github_integration_id=github_integration_id,
            branch=request.validated_data.get("branch"),
            runtime_adapter=request.validated_data.get("runtime_adapter"),
            model=request.validated_data.get("model"),
            reasoning_effort=request.validated_data.get("reasoning_effort"),
            sandbox_environment_id=request.validated_data.get("sandbox_environment_id"),
            custom_image_id=request.validated_data.get("custom_image_id"),
            client_provenance=get_task_client_provenance(request),
            profile=profile,
            initial_permission_mode=request.validated_data.get("initial_permission_mode"),
            signal_report_id=signal_report.id if signal_report is not None else None,
            code_access_allowed=code_access_allowed,
        )
        if result is None:
            return Response(status=status.HTTP_200_OK)
        return Response(
            WarmTaskResponseSerializer(
                {
                    "task_id": result.task_id,
                    "run_id": result.run_id,
                    "permission_mode_mutable": origin_product
                    in (
                        tasks_facade.TaskOriginProduct.USER_CREATED,
                        tasks_facade.TaskOriginProduct.POSTHOG_AI,
                    ),
                }
            ).data
        )

    @extend_schema(operation_id="tasks_warm_resume_create")
    @validated_request(
        request_serializer=WarmTaskResumeRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=WarmTaskResumeResponseSerializer,
                description="Successor Run provisioned, or an empty body when warming is unavailable or the source run changed.",
            ),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="PostHog Desktop access is required"
            ),
            404: OpenApiResponse(description="Task not found"),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Team is over its posthog_code usage limit"
            ),
        },
        summary="Warm a resumed task sandbox",
        description=(
            "Warm an idling successor for the task's latest terminal Run while the user composes the next "
            "message. The successor restores the prior snapshot when compatible and waits for the normal "
            "run endpoint to activate it. Best-effort: returns an empty body when warming is disabled, capped, "
            "or the task advanced to another Run."
        ),
        include_serializer_context=True,
    )
    @action(detail=True, methods=["post"], url_path="warm", url_name="warm-resume", required_scopes=["task:write"])
    def warm_resume(self, request, pk=None, **kwargs):
        _reject_scout_trial_run_creation(str(pk), self.team_id)
        if is_sandbox_origin_request(request):
            return _sandbox_run_disabled_response()
        gate = tasks_facade.task_control_runtime_and_origin(pk, self.team_id, self._user_id())
        if gate is None:
            raise NotFound()
        if not run_context.may_read_task_run_context(
            request=request,
            team_id=self.team_id,
            task_id=str(pk),
            run_id=str(request.validated_data["resume_from_run_id"]),
        ):
            raise PermissionDenied("The analytics data in this task run is not available to you.")
        if gate.runtime == tasks_facade.TaskRuntime.PI or not self._warm_enabled(gate.origin_product):
            return Response(status=status.HTTP_200_OK)
        if not tasks_facade.task_exempt_from_code_access(pk, self.team_id) and (
            access_response := code_access_required_response(request, self.organization, task_id=pk)
        ):
            return access_response

        user_id = self._user_id()
        if user_id is None:
            return Response(status=status.HTTP_200_OK)
        if limit_response := usage_limit_response(request.user, self.team_id):
            return limit_response

        result = tasks_facade.warm_task_resume_sandbox(
            pk,
            self.team_id,
            user_id,
            resume_from_run_id=request.validated_data["resume_from_run_id"],
            runtime_adapter=request.validated_data.get("runtime_adapter"),
            model=request.validated_data.get("model"),
            reasoning_effort=request.validated_data.get("reasoning_effort"),
            initial_permission_mode=request.validated_data.get("initial_permission_mode"),
        )
        if result is None:
            return Response(status=status.HTTP_200_OK)
        return Response(WarmTaskResumeResponseSerializer({"task_id": result.task_id, "run_id": result.run_id}).data)

    @staticmethod
    def _task_error_response(error: tasks_contracts.TaskValidationError) -> Response:
        if error.kind == "error":
            return Response(
                TaskRunErrorResponseSerializer({"error": error.detail}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if error.kind == "detail":
            body: dict[str, Any] = {"detail": error.detail}
            if error.code is not None:
                body["code"] = error.code
            if error.missing_artifact_ids is not None:
                body["missing_artifact_ids"] = error.missing_artifact_ids
            return Response(body, status=status.HTTP_400_BAD_REQUEST)
        if (refusal := _wake_refusal_response(error.code)) is not None:
            return refusal
        return Response(
            {"type": "validation_error", "code": error.code, "detail": error.detail, "attr": error.attr},
            status=status.HTTP_400_BAD_REQUEST,
        )

    @validated_request(
        request_serializer=TaskPresenceBeaconRequestSerializer,
        responses={
            204: OpenApiResponse(description="Presence recorded for this device."),
            404: OpenApiResponse(description="`device_id` does not match a push token registered by the caller."),
        },
        summary="Beacon presence for a device watching this task",
        description=(
            "Idempotent upsert: marks the calling user + `device_id` as actively watching this task "
            "for the next ~60 seconds. While at least one device for the user has a non-expired "
            "presence row for this task, the push fanout will skip ALL of that user's other "
            "registered devices for task notifications — the contract is 'if any device is "
            "demonstrably watching, suppress the others'. Clients call this every ~30s while the "
            "task screen is foregrounded. `device_id` is the UUID of the caller's UserPushToken row."
        ),
    )
    @action(
        detail=True,
        methods=["post", "delete"],
        url_path="presence",
        required_scopes=["task:write"],
    )
    def presence(self, request, pk=None, **kwargs):
        device_id = request.validated_data["device_id"]
        if request.method == "DELETE":
            outcome = tasks_facade.leave_task_presence(pk, self.team_id, self._user_id(), device_id=device_id)
        else:
            outcome = tasks_facade.beacon_task_presence(pk, self.team_id, self._user_id(), device_id=device_id)
        if outcome == "not_found":
            raise NotFound("device_id does not match a push token registered by the caller")
        return Response(status=status.HTTP_204_NO_CONTENT)


def _sandbox_bound_task_id(request) -> UUID | None:
    if not is_sandbox_oauth_request(request):
        return None
    return request.successful_authenticator.access_token.sandbox_task_id


def _writer_has_open_network(request: Request, team_id: int) -> bool:
    if is_sandbox_oauth_request(request):
        token = get_oauth_access_token(request)
        token_id = getattr(token, "id", None)
        return token_id is not None and tasks_facade.sandbox_token_has_open_network(
            team_id, token_id, task_id=getattr(token, "sandbox_task_id", None)
        )
    return get_oauth_access_token(request) is None or is_interactive_desktop_grant(request)


def _hidden_scout_trial_task_ids(request: Request, team_id: int) -> Iterable[UUID]:
    if is_sandbox_oauth_request(request):
        return tasks_facade.scout_trial_task_ids(team_id, visible_task_id=_sandbox_bound_task_id(request))
    # Ordinary reads already apply creator-only trial visibility in the facade.
    return ()


def _ensure_scout_trial_visible(request: Request, team_id: int, task_id: str) -> None:
    if not tasks_facade.is_scout_trial_task(task_id, team_id):
        return
    tag_queries(is_scout_experiment=True)
    if is_sandbox_oauth_request(request):
        if _sandbox_bound_task_id(request) != UUID(task_id):
            raise NotFound("Task not found")
    elif not tasks_facade.task_visible(task_id, team_id, request.user.pk):
        raise NotFound("Task not found")


def _reject_scout_trial_run_creation(task_id: str, team_id: int) -> None:
    if tasks_facade.is_scout_trial_task(task_id, team_id):
        raise ValidationError(
            {"detail": "Scout comparison tasks cannot start another run. Start a new comparison instead."}
        )


def is_sandbox_agent_request(request, task_id: str) -> bool:
    """True only for the task-bound sandbox OAuth identity, never a human session or key."""
    return _sandbox_bound_task_id(request) == UUID(task_id)


# Command methods that inject caller-authored content and drive a new model turn.
_HUMAN_STEERING_COMMAND_METHODS = frozenset({"user_message", "side_question"})
_PI_TURN_COMMAND_TYPES = frozenset({"prompt", "steer", "follow_up"})


def _command_starts_a_turn(method: str, params: object) -> bool:
    if method == "side_question":
        return True
    if method != "pi/rpc" or not isinstance(params, dict):
        return False
    command = params.get("command")
    return isinstance(command, dict) and command.get("type") in _PI_TURN_COMMAND_TYPES


@extend_schema(tags=["task-runs", "tasks"])
class TaskRunViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """
    API for managing task runs. Each run represents an execution of a task.
    """

    authentication_classes = [
        SessionAuthentication,
        PersonalAPIKeyAuthentication,
        OAuthAccessTokenAuthentication,
    ]
    permission_classes = [IsAuthenticated, APIScopePermission]
    scope_object = "task"
    http_method_names = ["get", "post", "patch", "head", "options"]
    pagination_class = TasksPagination
    # Fallback for drf-spectacular introspection only; every action declares its own
    # request/response schema via @validated_request / @extend_schema.
    serializer_class = TaskRunDetailSerializer
    _authorized_task_id: str | None = None
    _sent_by_run_sandbox: bool = False

    def initial(self, request: Request, *args: object, **kwargs: object) -> None:
        super().initial(request, *args, **kwargs)
        self._authorized_task_id = self._ensure_task_accessible()

    @staticmethod
    def _is_runtime_lifecycle_update(payload: object) -> bool:
        if (
            not isinstance(payload, dict)
            or not payload
            or set(payload) - {"status", "error_message", "error_type", "output", "state"}
        ):
            return False
        if "status" in payload and (
            not isinstance(payload["status"], str) or payload["status"] not in {"in_progress", "completed", "failed"}
        ):
            return False
        if "error_type" in payload and payload.get("status") != "failed":
            return False
        if "output" in payload and not (
            payload.get("status") in {"completed", "failed"} and tasks_facade.is_finish_report_output(payload["output"])
        ):
            return False
        if "state" in payload:
            state = payload["state"]
            if not isinstance(state, dict) or set(state) - {
                "token_usage",
                "budget_guard",
                "benjamin_version",
                "agent_version",
                "upstream_turn_retry",
            }:
                return False
        return True

    def dangerously_get_required_scopes(self, request: Request, view: object) -> list[str] | None:
        if self.action not in {
            "append_log",
            "set_summary",
            "set_output",
            "update",
            "partial_update",
            "artifacts_download",
            "retrieve",
        }:
            return None
        scopes = get_authenticator_scopes(request.successful_authenticator) or []
        runtime_scope = "internal_run:write" if "internal_run:write" in scopes else "scout_experiment_internal:read"
        if (
            "task:read" in scopes
            and runtime_scope in scopes
            and (
                self.action in {"append_log", "set_summary"}
                or self.action == "set_output"
                and runtime_scope == "internal_run:write"
                or self.action in {"update", "partial_update"}
                and self._is_runtime_lifecycle_update(request.data)
            )
            and run_context.is_sandbox_run_request(
                request=request,
                team_id=self.team_id,
                task_id=self._task_id(),
                run_id=self.kwargs.get("pk"),
            )
        ):
            return ["task:read", runtime_scope]
        if self.action == "artifacts_download":
            return ["task:read"]
        if self.action == "retrieve":
            return None
        return ["task:write"]

    def get_serializer_context(self):
        return {**super().get_serializer_context(), "team": self.team, "team_id": self.team.id}

    def handle_exception(self, exc):
        if isinstance(exc, TaskRunLogAppendUnserialized):
            return Response(
                TaskRunErrorResponseSerializer({"error": "Log append busy"}).data,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Retry-After": "2"},
            )
        return super().handle_exception(exc)

    def _task_id(self) -> str:
        task_id = self.kwargs.get("parent_lookup_task_id")
        if not task_id:
            raise NotFound("Task ID is required")
        try:
            UUID(task_id)
        except (ValueError, TypeError):
            raise NotFound("Task not found")
        return task_id

    def _user_id(self) -> int | None:
        return getattr(self.request.user, "id", None)

    def _is_sandbox_agent_request(self, task_id: str) -> bool:
        return is_sandbox_agent_request(self.request, task_id)

    # Actions that only read run state. The visibility-only exception creates a
    # separate analysis task without driving the target run. Other actions
    # require task control (not just visibility): public-channel visibility lets
    # teammates watch a run, never command it. connection_token is a GET but
    # mints a write-capable token, so it is deliberately absent.
    _READ_ONLY_ACTIONS = (
        "metadata",
        "list",
        "retrieve",
        "logs",
        "log_entries",
        "session_logs",
        "task_session",
        "compute_usage",
        "stream",
        "stream_token",
        "artifacts_presign",
        "artifacts_download",
        "artifacts_download_by_id",
        "artifacts_preview",
    )
    _VISIBILITY_ONLY_ACTIONS = ("analyze",)
    _AGENT_DRIVING_ACTIONS = ("command", "connection_token", "relay_message")
    _FIRST_MESSAGE_ACTIONS = ("command", "connection_token")

    def _one_shot_analysis_response(self, task_id: str) -> Response | None:
        """Refuse to add runs to a server-created analysis task; see the facade reader."""
        if not tasks_facade.task_is_one_shot_analysis(task_id, self.team_id):
            return None
        return Response(
            {"error": "An analysis task runs once. Start a new analysis instead."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def _cloud_run_access_response(self, task_id: str) -> Response | None:
        user = cast(User, self.request.user)
        if not tasks_facade.task_exempt_from_code_access(task_id, self.team_id) and (
            access_response := code_access_required_response(self.request, self.organization, task_id=task_id)
        ):
            return access_response
        return usage_limit_response(user, self.team_id)

    def _ensure_task_accessible(self) -> str:
        """Gate access to the parent task, including exact task-bound sandbox access."""
        if self._authorized_task_id is not None:
            return self._authorized_task_id
        task_id = self._task_id()
        is_read_only = self.action in self._READ_ONLY_ACTIONS
        is_visibility_only = self.action in self._VISIBILITY_ONLY_ACTIONS
        bypass_visibility = self._is_sandbox_agent_request(task_id) or (
            is_read_only and _can_bypass_visibility(self.request, self.team_id)
        )
        if not tasks_facade.task_accessible_for_run_view(
            task_id,
            self.team_id,
            self._user_id(),
            bypass_visibility=bypass_visibility,
            for_control=not (is_read_only or is_visibility_only),
            sandbox_task_id=_sandbox_bound_task_id(self.request),
            sandbox_request=is_sandbox_oauth_request(self.request),
        ):
            raise NotFound("Task not found")
        run_id = self.kwargs.get("pk")
        if run_id is not None:
            try:
                UUID(run_id)
            except (ValueError, TypeError):
                raise NotFound("Task run not found")
        self._sent_by_run_sandbox = run_context.is_sandbox_run_request(
            request=self.request,
            team_id=self.team_id,
            task_id=task_id,
            run_id=run_id,
            include_resume_sources=is_read_only,
        )
        if not self._sent_by_run_sandbox and not run_context.may_read_task_run_context(
            request=self.request, team_id=self.team_id, task_id=task_id, run_id=run_id
        ):
            raise PermissionDenied("The analytics data in this task run is not available to you.")
        if (
            not is_read_only
            and run_id is not None
            and not tasks_facade.task_run_matches_current_ownership(run_id, task_id, self.team_id)
        ):
            raise NotFound("Task run not found")
        if (
            not is_read_only
            and run_id is not None
            and is_sandbox_origin_request(self.request)
            and (
                (not self._sent_by_run_sandbox and self.action in self._AGENT_DRIVING_ACTIONS)
                or (
                    (not self._sent_by_run_sandbox or self.action in self._FIRST_MESSAGE_ACTIONS)
                    and tasks_facade.task_run_awaits_first_message(run_id, task_id, self.team_id)
                )
            )
        ):
            raise PermissionDenied("Task sandboxes cannot message or change this run")
        return task_id

    def _log_context_viewer(self) -> tasks_contracts.TaskRunContextViewer | None:
        if self._sent_by_run_sandbox:
            return None
        return run_context.context_viewer(request=self.request)

    def _get_run_or_404(self, pk) -> tasks_contracts.TaskRunDetailDTO:
        task_id = self._ensure_task_accessible()
        run = tasks_facade.get_task_run_detail(
            pk,
            task_id,
            self.team_id,
            include_agent_state=run_context.is_sandbox_run_request(
                request=self.request,
                team_id=self.team_id,
                task_id=task_id,
                run_id=pk,
                include_resume_sources=True,
            ),
            user_id=self._user_id(),
            analytics_context_reader=run_context.analytics_context_reader(request=self.request, team_id=self.team_id),
        )
        if run is None:
            raise NotFound()
        return run

    def _ensure_subscription_owner(self, task_id: str, run_id: str) -> None:
        run = tasks_facade.get_task_run_detail(run_id, task_id, self.team_id)
        if run is None:
            raise NotFound()
        tasks_facade.ensure_subscription_owner(run.state, self._user_id())

    @validated_request(
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="List of task runs"),
        },
        summary="List task runs",
        description="Get a list of runs for a specific task.",
    )
    def list(self, request, *args, **kwargs):
        task_id = self._ensure_task_accessible()
        runs = tasks_facade.list_task_runs(
            task_id,
            self.team_id,
            user_id=self._user_id(),
            analytics_context_reader=run_context.analytics_context_reader(request=request, team_id=self.team_id),
        )
        page = self.paginate_queryset(runs)
        if page is not None:
            return self.get_paginated_response(TaskRunDetailSerializer(page, many=True).data)
        return Response(TaskRunDetailSerializer(runs, many=True).data)

    @validated_request(
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="Task run"),
            404: OpenApiResponse(description="Task run not found"),
        },
        summary="Get task run",
        description="Retrieve a single run for a specific task.",
    )
    def retrieve(self, request, pk=None, **kwargs):
        return Response(TaskRunDetailSerializer(self._get_run_or_404(pk)).data)

    def _validation_error_response(self, error: tasks_contracts.TaskRunValidationError) -> Response:
        if error.kind == "detail":
            return Response({"detail": error.detail}, status=status.HTTP_400_BAD_REQUEST)
        if (refusal := _wake_refusal_response(error.code)) is not None:
            return refusal
        return Response(
            {"type": "validation_error", "code": error.code, "detail": error.detail, "attr": error.attr},
            status=status.HTTP_400_BAD_REQUEST,
        )

    @validated_request(
        request_serializer=TaskRunBootstrapCreateRequestSerializer,
        responses={
            201: OpenApiResponse(response=TaskRunDetailSerializer, description="Created task run"),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid task run payload"),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access is required",
            ),
            409: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="The task is done, or it already has a run in progress",
            ),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Team is over its posthog_code usage limit"
            ),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access could not be verified",
            ),
        },
        summary="Create task run",
        description="Create a new run for a specific task without starting execution.",
        include_serializer_context=True,
    )
    def create(self, request, *args, **kwargs):
        task_id = self._task_id()
        _reject_scout_trial_run_creation(task_id, self.team_id)
        environment = request.validated_data.get("environment", tasks_facade.TaskRunEnvironment.LOCAL)

        # Gate cloud runs before the run row is created; local runs aren't limited.
        if environment == tasks_facade.TaskRunEnvironment.CLOUD:
            if is_sandbox_origin_request(request):
                return _sandbox_run_disabled_response()
            if access_response := self._cloud_run_access_response(task_id):
                return access_response

        result = tasks_facade.bootstrap_task_run(
            task_id, self.team_id, self._user_id(), validated_data=dict(request.validated_data)
        )
        if result is None:
            raise NotFound("Task not found")
        if result.error is not None:
            return self._validation_error_response(result.error)
        return Response(TaskRunDetailSerializer(result.run).data, status=status.HTTP_201_CREATED)

    @validated_request(
        request_serializer=TaskRunStartRequestSerializer,
        responses={
            200: OpenApiResponse(response=TaskSerializer, description="Task with updated latest run"),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid start payload"),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access is required",
            ),
            404: OpenApiResponse(description="Task run not found"),
            409: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="The task is done"),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Team is over its posthog_code usage limit"
            ),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access could not be verified",
            ),
        },
        summary="Start task run",
        description="Start an existing cloud run after any initial run-scoped attachments have been uploaded.",
    )
    @action(detail=True, methods=["post"], url_path="start", required_scopes=["task:write"])
    def start(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        startable, run_source = tasks_facade.check_task_run_startable(pk, task_id, self.team_id)
        if startable == "not_found":
            raise NotFound()
        if is_sandbox_origin_request(request):
            return _sandbox_run_disabled_response()
        if run_source == RunSource.AGENT and not _agent_run_enabled(request, self.team):
            return _agent_run_disabled_response()

        if startable == "not_cloud":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Only cloud runs can be started via this endpoint"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if startable == "scheduled":
            return Response(
                TaskRunErrorResponseSerializer(
                    {
                        "error": "This run is scheduled to start automatically. Wait for it to start, or create a new run."
                    }
                ).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if startable.startswith("bad_status:"):
            current_status = startable.split(":", 1)[1]
            return Response(
                TaskRunErrorResponseSerializer(
                    {
                        "error": f"Only queued or not_started cloud runs can be started (current status: {current_status})"
                    }
                ).data,
                status=status.HTTP_400_BAD_REQUEST,
            )

        if tasks_facade.task_run_awaits_report_activation(pk, task_id, self.team_id):
            return Response(
                TaskRunErrorResponseSerializer({"error": tasks_facade.REPORT_WARM_RUN_NOT_ACTIVATED}).data,
                status=status.HTTP_409_CONFLICT,
            )

        # Backstop: don't launch the cloud workflow without Desktop access or for an over-limit team.
        if not tasks_facade.task_exempt_from_code_access(task_id, self.team_id) and (
            access_response := code_access_required_response(request, self.organization, task_id=task_id)
        ):
            return access_response
        if limit_response := usage_limit_response(request.user, self.team_id):
            return limit_response

        if one_shot_response := self._one_shot_analysis_response(task_id):
            return one_shot_response
        outcome, started_task_id = tasks_facade.start_task_run(
            pk, task_id, self.team_id, self._user_id(), validated_data=dict(request.validated_data)
        )
        if outcome == "not_found":
            raise NotFound()
        if outcome.startswith("missing_artifacts:"):
            missing = [m for m in outcome.split(":", 1)[1].split(",") if m]
            return Response(
                {
                    "detail": "Some pending_user_artifact_ids are invalid for this run",
                    "missing_artifact_ids": missing,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "ownership_changed":
            return Response(
                TaskRunErrorResponseSerializer(
                    {"error": "This run belongs to a previous task owner. Start a new run instead."}
                ).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "task_done":
            return _task_done_response()

        if started_task_id is None:
            raise NotFound()
        task_dto = tasks_facade.get_task_detail(started_task_id, self.team_id, self._user_id())
        if task_dto is None:
            raise NotFound()
        return Response(TaskSerializer(task_dto).data)

    @validated_request(
        request_serializer=TaskRunCancelRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunDetailSerializer,
                description=(
                    "Run already finished, or `only_if_awaiting_first_message` was set and the run has "
                    "since received its first message; returned unchanged"
                ),
            ),
            202: OpenApiResponse(response=TaskRunDetailSerializer, description="Cancellation accepted"),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Run is not a cloud run"),
            404: OpenApiResponse(description="Task run not found"),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="Cancellation could not be delivered; safe to retry",
            ),
        },
        summary="Cancel task run",
        description="Stop an active cloud run. Interrupts the agent, snapshots interactive sessions for "
        "later resume, tears down the sandbox, and marks the run cancelled. Idempotent: cancelling a "
        "finished run returns it unchanged.",
        strict_request_validation=True,
    )
    @action(detail=True, methods=["post"], url_path="cancel", required_scopes=["task:write"])
    def cancel(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        outcome, run = tasks_cancellation.cancel_task_run(
            pk,
            task_id,
            self.team_id,
            reason=request.validated_data.get("reason"),
            source="api",
            requested_by_user_id=request.user.id,
            requested_by_distinct_id=request.user.distinct_id,
            only_if_awaiting_first_message=request.validated_data.get("only_if_awaiting_first_message", False),
        )
        if outcome == "not_found" or run is None:
            raise NotFound()
        if outcome in ("already_terminal", "already_activated"):
            return Response(TaskRunDetailSerializer(run).data)
        if outcome == "not_cloud":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Only cloud runs can be cancelled via this endpoint"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "unavailable":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Could not reach the run's workflow; try again"}).data,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(TaskRunDetailSerializer(run).data, status=status.HTTP_202_ACCEPTED)

    @validated_request(
        request_serializer=TaskRunUpdateSerializer,
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="Updated task run"),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid update data"),
            404: OpenApiResponse(description="Task run not found"),
        },
        summary="Update task run",
        description="Update a task run with status, stage, branch, output, and state information.",
        strict_request_validation=True,
    )
    def update(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    @validated_request(
        request_serializer=TaskRunUpdateSerializer,
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="Updated task run"),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid update data"),
            404: OpenApiResponse(description="Task run not found"),
        },
        summary="Update task run",
        strict_request_validation=True,
    )
    def partial_update(self, request, *args, **kwargs):
        pk = kwargs.get("pk")
        if pk is None:
            raise NotFound()
        task_id = self._ensure_task_accessible()
        # only_if_non_terminal: a run cancelled out of band (loop cancel_previous, owner deactivation)
        # must not be resurrected to completed/failed by a stale in-flight agent PATCH. A terminal run
        # is done, so a late PATCH is a no-op, not an overwrite.
        run = tasks_facade.update_task_run(
            pk,
            task_id,
            self.team_id,
            validated_data=dict(request.validated_data),
            only_if_non_terminal=True,
            caller_is_agent=self._is_sandbox_agent_request(task_id),
            user_id=self._user_id(),
        )
        if run is None:
            raise NotFound()
        return Response(TaskRunDetailSerializer(run).data)

    @validated_request(
        request_serializer=TaskRunSetOutputRequestSerializer,
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="Run with updated output"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Set run output",
        description="Update the output field for a task run (e.g., PR URL, commit SHA, etc.)",
    )
    @action(
        detail=True,
        methods=["patch"],
        url_path="set_output",
    )
    def set_output(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        output_data = request.validated_data["output"]

        validation_error = tasks_facade.validate_set_output(pk, task_id, self.team_id, output=output_data)
        if validation_error is not None:
            return Response(
                TaskRunErrorResponseSerializer({"error": validation_error}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )

        run = tasks_facade.set_task_run_output(pk, task_id, self.team_id, output=output_data, user_id=self._user_id())
        if run is None:
            raise NotFound()
        return Response(TaskRunDetailSerializer(run).data)

    @validated_request(
        request_serializer=TaskRunSetSummaryRequestSerializer,
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="Run with updated task summary"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Set task run summary",
        description="Replace the running summary for a task run, and optionally its slug tags.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["patch"],
        url_path="set_summary",
    )
    def set_summary(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        scopes = get_authenticator_scopes(request.successful_authenticator) or []
        run = tasks_facade.set_task_run_summary(
            pk,
            task_id,
            self.team_id,
            summary=request.validated_data["summary"],
            tags=request.validated_data.get("tags"),
            sync_task_tags="internal_run:write" not in scopes or "task:write" in scopes,
            include_agent_state=run_context.is_sandbox_run_request(
                request=self.request,
                team_id=self.team_id,
                task_id=task_id,
                run_id=pk,
            ),
            user_id=self._user_id(),
            analytics_context_reader=run_context.analytics_context_reader(request=self.request, team_id=self.team_id),
        )
        if run is None:
            raise NotFound()
        return Response(TaskRunDetailSerializer(run).data)

    @validated_request(
        request_serializer=TaskRunAppendLogRequestSerializer,
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="Run with updated log"),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid log entries"),
            404: OpenApiResponse(description="Run not found"),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Log is locked by another append; retry"
            ),
        },
        summary="Append log entries",
        description="Append one or more log entries to the task run log array",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="append_log",
    )
    def append_log(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        timer = ServerTimingsGathered()

        entries = request.validated_data["entries"]
        with timer("s3_append"):
            run = tasks_facade.append_task_run_log(
                pk,
                task_id,
                self.team_id,
                entries=entries,
                sent_by_run_sandbox=self._sent_by_run_sandbox,
            )
        if run is None:
            raise NotFound()

        response = Response(TaskRunDetailSerializer(run).data)
        response["Server-Timing"] = timer.to_header_string()
        return response

    @extend_schema(
        request=None,
        responses={
            204: OpenApiResponse(description="Heartbeat recorded"),
            404: OpenApiResponse(description="Run not found"),
            409: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="The run cannot take heartbeats"),
        },
        summary="Record a local run heartbeat",
        description=(
            "Tell the server that a local run is still alive. The client that drives a local run calls "
            "this about every 5 minutes while it holds the run open. A heartbeat reopens a local run that "
            "the server had completed. Cloud runs report their own heartbeats, so this endpoint refuses "
            "them, along with failed and cancelled runs and runs of a finished task."
        ),
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="heartbeat",
        required_scopes=["task:write"],
    )
    def heartbeat(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        outcome = tasks_facade.record_local_task_run_heartbeat(pk, task_id, self.team_id)
        if outcome == "not_found":
            raise NotFound()
        if outcome == "not_live_local":
            return Response(
                TaskRunErrorResponseSerializer(
                    {"error": "This run can no longer take heartbeats. Start a new run to keep working."}
                ).data,
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="Run with the boundary recorded"),
            404: OpenApiResponse(description="Run not found"),
            409: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Run is still active; send /clear to its agent"
            ),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Log is locked by another append; retry"
            ),
        },
        summary="Clear conversation history",
        description=(
            "Record a `/clear` boundary in a finished run's log so the next run in the chain "
            "starts with an empty conversation. Its artifacts and visible history "
            "are unaffected. Only for a finished run: an active one has an agent that owns the "
            "clear, so send `/clear` to it as an ordinary message instead."
        ),
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="clear_conversation",
        required_scopes=["task:write"],
    )
    def clear_conversation(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        outcome, run = tasks_facade.clear_task_run_conversation(pk, task_id, self.team_id)
        if outcome == "not_found":
            raise NotFound()
        if outcome == "not_terminal":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Run is still active; send /clear to its agent instead"}).data,
                status=status.HTTP_409_CONFLICT,
            )
        if run is None:
            raise NotFound()
        return Response(TaskRunDetailSerializer(run).data)

    @extend_schema(
        responses={
            200: TaskSessionResponseSerializer,
            404: OpenApiResponse(description="Task session not found"),
        },
        summary="Get active task session storage access",
    )
    @action(detail=True, methods=["get"], url_path="task_session", required_scopes=["task:read"])
    def task_session(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        result = tasks_facade.get_task_run_session(pk, task_id, self.team_id)
        if result is None:
            raise NotFound()
        session_id, download_url, content_sha256 = result
        return Response(
            TaskSessionResponseSerializer(
                {
                    "id": session_id,
                    "download_url": download_url,
                    "content_sha256": content_sha256,
                }
            ).data
        )

    @extend_schema(
        responses={
            200: TaskRunComputeUsageResponseSerializer,
            404: OpenApiResponse(description="Task run not found"),
        },
        summary="Get task run compute usage",
        description="Return the estimated sandbox compute cost of a task run and the credits meter that bills it. "
        "Unlike the task usage endpoint, it does not read model spend.",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="compute_usage",
        required_scopes=["task:read"],
        throttle_classes=[TaskRunComputeUsageThrottle],
    )
    def compute_usage(self, request: Request, pk: str | None = None, **kwargs: Any) -> Response:
        run = self._get_run_or_404(pk)
        compute = get_task_compute_cost(team_id=self.team_id, task_id=run.task, run_id=run.id)
        return Response(
            TaskRunComputeUsageResponseSerializer(
                {
                    "compute_cost_usd": compute.cost_usd,
                    "billing_meter": compute.billing_meter,
                }
            ).data
        )

    @extend_schema(
        request=OpenApiTypes.BINARY,
        parameters=[
            OpenApiParameter(
                name="X-Sandbox-ID",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.HEADER,
                required=True,
                description="Active sandbox identifier",
            ),
            OpenApiParameter(
                name="X-Task-Run-Token",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.HEADER,
                required=True,
                description="Sandbox-scoped task run token",
            ),
            OpenApiParameter(
                name="If-Match",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.HEADER,
                required=True,
                description="Expected current content SHA-256 digest, or none for an empty session",
            ),
        ],
        responses={
            200: TaskSessionSyncResponseSerializer,
            400: OpenApiResponse(description="Missing required header"),
            403: OpenApiResponse(description="Invalid task run token"),
            404: OpenApiResponse(description="Task session not found"),
            409: OpenApiResponse(response=TaskRunErrorResponseSerializer),
        },
        summary="Replace the active native task session",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="task_session_sync",
        required_scopes=["task:write"],
        parser_classes=[OctetStreamParser],
    )
    def sync_task_session(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        sandbox_id = request.headers.get("X-Sandbox-ID")
        if not sandbox_id:
            raise ValidationError({"X-Sandbox-ID": "This header is required."})
        task_run_token = request.headers.get("X-Task-Run-Token")
        if not task_run_token or not tasks_facade.validate_task_run_sandbox_token(
            task_run_token,
            pk,
            task_id,
            self.team_id,
            sandbox_id,
        ):
            raise PermissionDenied("The task run token is invalid")
        if_match = request.headers.get("If-Match")
        if if_match is None:
            raise ValidationError({"If-Match": "This header is required."})
        expected_content_sha256 = if_match.strip().strip('"')
        if expected_content_sha256 == "none":
            expected_content_sha256 = None

        try:
            result = tasks_facade.sync_task_run_session(
                pk,
                task_id,
                self.team_id,
                sandbox_id=sandbox_id,
                expected_content_sha256=expected_content_sha256,
                content=request.data,
            )
        except ValueError as error:
            return Response(
                TaskRunErrorResponseSerializer({"error": str(error)}).data,
                status=status.HTTP_409_CONFLICT,
            )
        if result is None:
            raise NotFound()
        session_id, content_sha256 = result
        return Response(TaskSessionSyncResponseSerializer({"id": session_id, "content_sha256": content_sha256}).data)

    @validated_request(
        request_serializer=TaskRunSubscriptionTokenRequestSerializer,
        parameters=[
            OpenApiParameter(
                name="X-Task-Run-Token",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.HEADER,
                required=True,
                description="Run-scoped Codex subscription token handed to the agent-server at launch",
            ),
        ],
        responses={
            200: OpenApiResponse(
                response=TaskRunSubscriptionTokenResponseSerializer,
                description="Short-lived ChatGPT access token for this run",
            ),
            400: OpenApiResponse(description="Missing required header"),
            403: OpenApiResponse(description="Caller is not this run's sandbox, or the run token is invalid"),
            404: OpenApiResponse(description="Task run not found"),
            409: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="reauth_required: the run owner must reconnect their ChatGPT account",
            ),
            502: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="openai_unavailable: OpenAI did not answer the token refresh",
            ),
        },
        summary="Issue a ChatGPT access token for a Codex run",
        description="Give the run's agent-server a short-lived ChatGPT access token from the run owner's connected "
        "account. Only the run's sandbox may call this, and it must present the run token it received at "
        "launch. Send the digest of a token Codex rejected so the server refreshes it early, once.",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="subscription_token",
        required_scopes=["task:write"],
    )
    def subscription_token(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        if not is_sandbox_agent_request(request, task_id):
            raise PermissionDenied("Only this run's sandbox can request its ChatGPT access token.")
        run_token = request.headers.get("X-Task-Run-Token")
        if not run_token:
            raise ValidationError({"X-Task-Run-Token": "This header is required."})
        try:
            grant = tasks_facade.issue_codex_subscription_access_grant(
                pk,
                task_id,
                self.team_id,
                run_token=run_token,
                rejected_access_token_sha256=request.validated_data.get("rejected_access_token_sha256"),
            )
        except CodexReauthRequired:
            return Response(
                TaskRunErrorResponseSerializer(
                    {"error": "The ChatGPT account for this run must be reconnected.", "code": "reauth_required"}
                ).data,
                status=status.HTTP_409_CONFLICT,
            )
        except CodexAuthError:
            return Response(
                TaskRunErrorResponseSerializer(
                    {"error": "OpenAI did not answer the token refresh.", "code": "openai_unavailable"}
                ).data,
                status=status.HTTP_502_BAD_GATEWAY,
            )
        if grant is None:
            raise PermissionDenied("The task run token is invalid")
        return Response(
            TaskRunSubscriptionTokenResponseSerializer(
                {
                    "access_token": grant.access_token,
                    "account_id": grant.account_id,
                    "plan_type": grant.plan_type,
                    "expires_at": grant.expires_at,
                }
            ).data
        )

    @validated_request(
        request_serializer=TaskRunRelayMessageRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunRelayMessageResponseSerializer,
                description="Relay accepted",
            ),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Relay run message to Slack",
        description="Queue a Slack relay workflow to post a run message into the mapped Slack thread.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="relay_message",
        required_scopes=["task:write"],
    )
    def relay_message(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        trace_id = request.validated_data.get("trace_id")
        relay_status, relay_id = tasks_facade.relay_task_run_message(
            pk,
            task_id,
            self.team_id,
            text=request.validated_data["text"],
            text_parts=request.validated_data.get("text_parts"),
            message_id=request.validated_data.get("message_id"),
            # Validated as a UUID, carried on as the string form the events it ends up on use.
            trace_id=str(trace_id) if trace_id else None,
        )
        if relay_status == "failed":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Failed to queue Slack relay"}).data,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if relay_status == "accepted":
            return Response({"status": "accepted", "relay_id": relay_id})
        return Response({"status": "skipped"})

    @validated_request(
        request_serializer=TaskRunArtifactsUploadRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunArtifactsUploadResponseSerializer,
                description="Run with updated artifact manifest",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid artifact payload"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Upload artifacts for a task run",
        description="Persist task artifacts to S3 and attach them to the run manifest.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="artifacts",
        required_scopes=["task:write"],
    )
    def artifacts(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        result = tasks_facade.upload_task_run_artifacts(
            pk,
            task_id,
            self.team_id,
            artifacts=request.validated_data["artifacts"],
            uploaded_by="agent" if self._is_sandbox_agent_request(task_id) else "user",
            written_with_open_network=_writer_has_open_network(request, self.team_id),
        )
        if result is None:
            raise NotFound()
        _uploaded, manifest = result
        serializer = TaskRunArtifactsUploadResponseSerializer({"artifacts": manifest})
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskRunPostHogReferencesRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunPostHogReferencesResponseSerializer,
                description="Run with updated reference artifacts",
            ),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Register PostHog object references for a task run",
        description="Attach live PostHog object references to the run artifact manifest without uploading files.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="artifacts/references",
        required_scopes=["task:write"],
    )
    def artifacts_references(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        manifest = tasks_facade.register_task_run_posthog_references(
            pk,
            task_id,
            self.team_id,
            references=request.validated_data["references"],
            caller_is_agent=is_sandbox_agent_request(request, task_id),
            acting_user_id=self._user_id(),
        )
        if manifest is None:
            raise NotFound()
        serializer = TaskRunPostHogReferencesResponseSerializer({"artifacts": manifest})
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskRunArtifactsPrepareUploadRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunArtifactsPrepareUploadResponseSerializer,
                description="Prepared uploads for the requested artifacts",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid artifact payload"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Prepare direct uploads for task run artifacts",
        description="Reserve S3 object keys for task artifacts and return presigned POST forms for direct uploads.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="artifacts/prepare_upload",
        required_scopes=["task:write"],
    )
    def artifacts_prepare_upload(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        prepared, ok = tasks_facade.prepare_task_run_artifact_uploads(
            pk,
            task_id,
            self.team_id,
            artifacts=request.validated_data["artifacts"],
            upload_expiration_seconds=tasks_facade.TASK_RUN_ARTIFACT_UPLOAD_EXPIRATION_SECONDS,
            form_overhead_bytes=TASK_RUN_ARTIFACT_UPLOAD_FORM_OVERHEAD_BYTES,
        )
        if prepared is None and ok:
            raise NotFound()
        if not ok:
            return Response(
                TaskRunErrorResponseSerializer({"error": "Unable to generate upload URL"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = TaskRunArtifactsPrepareUploadResponseSerializer({"artifacts": prepared})
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskRunArtifactsFinalizeUploadRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunArtifactsFinalizeUploadResponseSerializer,
                description="Run with updated artifact manifest",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid artifact payload"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Finalize direct uploads for task run artifacts",
        description="Verify directly uploaded S3 objects and attach them to the run artifact manifest.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="artifacts/finalize_upload",
        required_scopes=["task:write"],
    )
    def artifacts_finalize_upload(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        is_agent_upload = self._is_sandbox_agent_request(task_id)
        finalized_entries, error = tasks_facade.finalize_task_run_artifact_uploads(
            pk,
            task_id,
            self.team_id,
            artifacts=request.validated_data["artifacts"],
            uploaded_by="agent" if is_agent_upload else "user",
            uploaded_by_user_id=None if is_agent_upload else self._user_id(),
            written_with_open_network=_writer_has_open_network(request, self.team_id),
        )
        if finalized_entries is None and error is None:
            raise NotFound()
        if error is not None:
            return Response(
                TaskRunErrorResponseSerializer({"error": error}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = TaskRunArtifactsFinalizeUploadResponseSerializer({"artifacts": finalized_entries})
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskRunArtifactPresignRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunArtifactPresignResponseSerializer,
                description="Presigned URL for the requested artifact",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid request"),
            404: OpenApiResponse(description="Artifact not found"),
        },
        summary="Generate presigned URL for an artifact",
        description="Returns a temporary, signed URL that can be used to download a specific artifact.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="artifacts/presign",
        required_scopes=["task:read"],
    )
    def artifacts_presign(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        storage_path = request.validated_data["storage_path"]
        url, error = tasks_facade.presign_task_run_artifact(pk, task_id, self.team_id, storage_path=storage_path)
        if url is None and error is None:
            raise NotFound()
        if error == "not_found":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Artifact not found on this run"}).data,
                status=status.HTTP_404_NOT_FOUND,
            )
        if error == "unavailable":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Unable to generate download URL"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = TaskRunArtifactPresignResponseSerializer({"url": url, "expires_in": 3600})
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskRunArtifactsDismissRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunArtifactsDismissResponseSerializer,
                description="Run with updated artifact manifest",
            ),
            404: OpenApiResponse(description="Artifact not found"),
        },
        summary="Dismiss or restore task run artifacts",
        description=(
            "Hides artifacts from clients without deleting them from storage, so a file dismissed "
            "by mistake can be restored."
        ),
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="artifacts/dismiss",
        required_scopes=["task:write"],
    )
    def artifacts_dismiss(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        manifest, error = tasks_facade.set_task_run_artifacts_dismissed(
            pk,
            task_id,
            self.team_id,
            artifact_ids=request.validated_data["artifact_ids"],
            dismissed=request.validated_data["dismissed"],
        )
        if error == "not_found":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Artifact not found on this run"}).data,
                status=status.HTTP_404_NOT_FOUND,
            )
        if manifest is None:
            raise NotFound()
        return Response(TaskRunArtifactsDismissResponseSerializer({"artifacts": manifest}).data)

    @validated_request(
        request_serializer=TaskRunArtifactPresignRequestSerializer,
        responses={
            200: OpenApiResponse(
                description="Artifact content",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid request"),
            404: OpenApiResponse(description="Artifact not found"),
        },
        summary="Download an artifact through the backend",
        description="Streams artifact content for a task run artifact after validating that it belongs to the run.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="artifacts/download",
    )
    def artifacts_download(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        storage_path = request.validated_data["storage_path"]

        # Walk the resume chain because a resumed run can reference artifacts from an ancestor.
        content, artifact, error = tasks_facade.read_task_run_artifact(
            pk, task_id, self.team_id, storage_path=storage_path
        )
        if content is None and artifact is None and error is None:
            raise NotFound()
        if error == "not_found":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Artifact not found on this run"}).data,
                status=status.HTTP_404_NOT_FOUND,
            )
        if error == "read_failed":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Unable to read artifact"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if error == "content_missing":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Artifact content not found"}).data,
                status=status.HTTP_404_NOT_FOUND,
            )
        if artifact is None:
            raise NotFound()

        response = HttpResponse(
            content,
            content_type=str(artifact.get("content_type") or "application/octet-stream"),
        )
        response["Cache-Control"] = "no-cache"
        response["Content-Disposition"] = (
            f'attachment; filename="{os.path.basename(str(artifact.get("name") or "artifact"))}"'
        )
        return response

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "artifact_id",
                OpenApiTypes.STR,
                OpenApiParameter.PATH,
                description="Manifest id of the artifact to download",
            )
        ],
        responses={
            302: OpenApiResponse(description="Redirect to a short-lived presigned download URL"),
            400: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Unable to generate download URL"
            ),
            404: OpenApiResponse(description="Artifact not found"),
        },
        summary="Download a task run artifact by id",
        description=(
            "Redirects to a short-lived presigned URL for the artifact, so callers can share a stable "
            "link instead of a raw presigned URL."
        ),
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"artifacts/(?P<artifact_id>[^/]+)/download",
        required_scopes=["task:read"],
    )
    def artifacts_download_by_id(self, request, pk=None, artifact_id=None, **kwargs):
        task_id = self._ensure_task_accessible()
        url, error = tasks_facade.presign_task_run_artifact_download(pk, task_id, self.team_id, artifact_id=artifact_id)
        if error == "unavailable":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Unable to generate download URL"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if url is None:
            raise NotFound()
        return HttpResponseRedirect(url)

    @extend_schema(
        parameters=[
            OpenApiParameter("artifact_id", OpenApiTypes.STR, OpenApiParameter.PATH, description="Artifact id"),
            OpenApiParameter(
                "version",
                OpenApiTypes.INT,
                OpenApiParameter.QUERY,
                description="Living artifact version",
                required=False,
            ),
            OpenApiParameter(
                "scripts",
                OpenApiTypes.BOOL,
                OpenApiParameter.QUERY,
                description=(
                    "Return a URL whose page runs its scripts. Without it the page renders with scripts off. "
                    "Refused when scripts_available is false."
                ),
                required=False,
            ),
        ],
        responses={
            200: TaskRunArtifactPreviewResponseSerializer,
            400: OpenApiResponse(description="Invalid version or scripts value"),
            403: OpenApiResponse(description="Scripts or analytics data are not available to the caller"),
            404: OpenApiResponse(description="HTML artifact not found"),
            503: OpenApiResponse(description="Artifact preview origin unavailable"),
        },
        summary="Open an isolated HTML artifact preview",
        description=(
            "Returns a short-lived URL for one HTML artifact version on the artifact origin. "
            "The page runs its scripts only when scripts=true."
        ),
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"artifacts/(?P<artifact_id>[^/]+)/preview",
        required_scopes=["task:read"],
    )
    def artifacts_preview(self, request, pk=None, artifact_id=None, **kwargs):
        task_id = self._ensure_task_accessible()
        raw_version = request.query_params.get("version")
        if raw_version is not None and (
            len(raw_version) > 20 or not raw_version.isascii() or not raw_version.isdecimal() or int(raw_version) < 1
        ):
            raise ValidationError({"version": "Enter a positive version number."})
        version = int(raw_version) if raw_version is not None else None
        raw_scripts = request.query_params.get("scripts", "false")
        if raw_scripts not in ("true", "false"):
            raise ValidationError({"scripts": "Enter true or false."})
        run_scripts = raw_scripts == "true"
        if version is not None and not run_context.may_read_task_run_context(
            request=request, team_id=self.team_id, task_id=task_id, run_id=None
        ):
            raise PermissionDenied("The analytics data in this task run is not available to you.")
        if version is None:
            artifact = tasks_facade.task_run_artifact_entry(pk, task_id, self.team_id, artifact_id=artifact_id)
            if artifact is None or not tasks_facade.is_html_artifact(
                str(artifact.get("name") or ""), str(artifact.get("content_type") or "")
            ):
                raise NotFound()
            stored_sha256 = artifact.get(tasks_facade.ARTIFACT_SCRIPT_SHA256_KEY)
            script_digest = stored_sha256 if isinstance(stored_sha256, str) else None
        else:
            preview, error = tasks_facade.describe_task_run_living_artifact_version(
                pk, task_id, self.team_id, artifact_id=artifact_id, version=version
            )
            if (
                error is not None
                or preview is None
                or not tasks_facade.is_html_artifact(preview.name, preview.content_type)
            ):
                raise NotFound()
            script_digest = preview.script_sha256
        scripts_available = script_digest is not None
        if run_scripts and not scripts_available:
            raise PermissionDenied(
                "Scripts can't run in this artifact because its task run has limited network access."
            )
        url = create_artifact_preview_url(
            team_id=self.team_id,
            task_id=task_id,
            run_id=str(pk),
            artifact_id=artifact_id,
            version=version,
            script_digest=script_digest if run_scripts else None,
        )
        if url is None:
            return Response({"error": "Artifact preview is unavailable"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(
            TaskRunArtifactPreviewResponseSerializer({"url": url, "scripts_available": scripts_available}).data
        )

    def _preview_unavailable_page(self, outcome: str, task_id: str) -> HttpResponse:
        if outcome == "ended":
            heading = "This preview has ended"
            body = "Rerun the task to start a new one."
        elif outcome == "unavailable":
            heading = "This preview isn't reachable right now"
            body = "Try again in a moment."
        else:
            heading = "This preview isn't ready yet"
            body = "PostHog is still starting in the sandbox. Refresh this page in a moment."
        task_url = escape(absolute_uri(f"/project/{self.team_id}/tasks/{task_id}"))
        html = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{escape(heading)}</title></head>"
            '<body style="font-family: system-ui, sans-serif; margin: 3rem auto; max-width: 32rem; padding: 0 1rem;">'
            f'<h1 style="font-size: 1.25rem;">{escape(heading)}</h1>'
            f"<p>{escape(body)}</p>"
            f'<p><a href="{task_url}">Back to the task</a></p>'
            "</body></html>"
        )
        response = HttpResponse(html, content_type="text/html; charset=utf-8")
        response["Cache-Control"] = "no-store"
        return response

    @extend_schema(
        responses={
            200: OpenApiResponse(description="HTML page explaining that the preview is not ready yet or has ended"),
            302: OpenApiResponse(description="Redirect to the sandbox preview with a freshly minted access token"),
            403: OpenApiResponse(description="Refused during read-only impersonation"),
            404: OpenApiResponse(description="Task run not found"),
        },
        summary="Open the dev stack preview for a task run",
        description=(
            "Redirects to the PostHog dev stack running inside this run's sandbox. A fresh sandbox "
            "access token is minted on every request and carried only in the redirect target, so it "
            "is never persisted or returned in a response body. When the run has no preview, or its "
            "sandbox has stopped, this renders a short HTML page instead."
        ),
    )
    @action(detail=True, methods=["get"], url_path="preview", required_scopes=["task:write"])
    def preview(self, request, pk=None, **kwargs):
        if is_read_only_impersonation(request):
            raise PermissionDenied(
                "This action is not allowed during read-only user impersonation.", code="impersonation_read_only"
            )
        task_id = self._ensure_task_accessible()
        redirect = tasks_facade.resolve_task_run_preview_redirect(
            pk, task_id, self.team_id, user_id=cast(User, request.user).id
        )
        if redirect is None:
            raise NotFound()
        if redirect.outcome == "ready" and redirect.redirect_url:
            response = HttpResponseRedirect(redirect.redirect_url)
            response["Cache-Control"] = "no-store"
            return response
        return self._preview_unavailable_page(redirect.outcome, task_id)

    @validated_request(
        responses={
            200: OpenApiResponse(
                response=TaskRunAnalyzeResponseSerializer,
                description="An analysis task already exists for this run",
            ),
            201: OpenApiResponse(
                response=TaskRunAnalyzeResponseSerializer,
                description="Analysis task created",
            ),
            400: OpenApiResponse(description="The run cannot be analyzed (for example, it has no log yet)"),
            403: OpenApiResponse(description="AI data processing is not approved for this organization"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Analyze this run",
        description=(
            "Create a PostHog-funded analysis task that reviews this run's transcript for "
            "inefficiencies and reports findings. Idempotent per run: if an analysis task already "
            "exists for this run, it is returned instead of creating another. The analysis is not "
            "billed to the customer."
        ),
    )
    @action(detail=True, methods=["post"], url_path="analyze", required_scopes=["task:write"])
    def analyze(self, request: Request, pk: str, **kwargs: Any) -> Response:
        if self.team.organization.is_ai_data_processing_approved is not True:
            return Response(
                {"error": "Enable AI data processing for this organization to analyze runs."},
                status=status.HTTP_403_FORBIDDEN,
            )
        task_id = self._ensure_task_accessible()
        if not tasks_facade.task_analysis_enabled(self.team, cast(User, request.user)):
            return Response(
                {"error": "Run analysis is not enabled for this organization."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if is_sandbox_origin_request(request):
            return Response(
                {"error": "An agent run cannot start an analysis."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            result = tasks_facade.analyze_task_run(pk, task_id, self.team_id, user_id=cast(User, request.user).id)
        except TaskAnalysisError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if result is None:
            raise NotFound()
        analysis_task_id, created = result
        return Response(
            TaskRunAnalyzeResponseSerializer({"analysis_task_id": analysis_task_id, "created": created}).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @validated_request(
        request_serializer=TaskRunAnalysisActivityRequestSerializer,
        responses={
            201: OpenApiResponse(
                response=TaskRunAnalysisActivityResponseSerializer,
                description="Activity stored on the run, or the index of the identical activity already stored",
            ),
            400: OpenApiResponse(
                description="The activity is invalid, overlaps a stored activity, or the run already holds the maximum"
            ),
            403: OpenApiResponse(description="Only the run's own analysis sandbox may report activities"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Report an analysis activity",
        description=(
            "Store one activity record on a task-analysis run. Only the run's own task-bound sandbox "
            "agent may call it, and only on a task-analysis run. Activities arrive in log order and do "
            "not overlap. An exact repeat of a stored activity returns its index without storing it "
            "again. The activities list is server-owned: it is not writable through the run update endpoint."
        ),
        strict_request_validation=True,
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(detail=True, methods=["post"], url_path="analysis-activity", required_scopes=["task:write"])
    def analysis_activity(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        if not self._is_sandbox_agent_request(task_id):
            return Response(
                {"error": "Only the run's own analysis agent can report activities."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            index = tasks_facade.report_task_analysis_activity(
                pk, task_id, self.team_id, activity=dict(request.validated_data)
            )
        except TaskAnalysisError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if index is None:
            raise NotFound()
        return Response(
            TaskRunAnalysisActivityResponseSerializer({"activity_index": index}).data,
            status=status.HTTP_201_CREATED,
        )

    @validated_request(
        query_serializer=TaskRunLogsQuerySerializer,
        extensions={"x-product": "logs"},
        responses=TASK_RUN_LOGS_RESPONSES,
        summary="Get task run logs",
        description=TASK_RUN_LOGS_DESCRIPTION,
        deprecated=True,
    )
    @action(detail=True, methods=["get"], url_path="logs", required_scopes=["task:read"])
    def logs(self, request, pk=None, **kwargs):
        return self._logs_response(request, pk)

    @validated_request(
        query_serializer=TaskRunLogsQuerySerializer,
        responses=TASK_RUN_LOGS_RESPONSES,
        summary="Get task run log entries",
        description=TASK_RUN_LOGS_DESCRIPTION,
    )
    @action(detail=True, methods=["get"], url_path="log_entries", required_scopes=["task:read"])
    def log_entries(self, request, pk=None, **kwargs):
        return self._logs_response(request, pk)

    def _logs_response(self, request, pk) -> HttpResponse:
        task_id = self._ensure_task_accessible()
        query = request.validated_query_data
        json_output = query["output"] == TaskRunLogsOutput.JSON
        page_read = json_output or not query.keys().isdisjoint(TASK_RUN_LOG_PAGE_FIELDS)
        timer = ServerTimingsGathered()
        log_headers: dict[str, str] = {}
        log_page: tasks_contracts.TaskRunLogPageDTO | None = None
        viewer = self._log_context_viewer()
        include_history = query["scope"] == TaskRunLogsScope.CHAIN
        with timer("s3_read"), _run_context_denied():
            if "tail_bytes" in query:
                log_slice = tasks_facade.read_task_run_conversation_log_slice(
                    pk,
                    task_id,
                    self.team_id,
                    tail_bytes=query["tail_bytes"],
                    before=query.get("before"),
                    start=query.get("start"),
                    viewer=viewer,
                    include_history=include_history,
                )
                log_content = log_slice.content if log_slice else None
                if log_slice is not None and log_slice.sliced:
                    log_headers = {
                        "X-Log-Offset": str(log_slice.offset),
                        "X-Log-Count": str(log_slice.count),
                        "X-Log-Preamble": str(log_slice.preamble),
                        "X-Log-Turns-Before": str(log_slice.turns_before),
                        "X-Log-Origin": log_slice.origin,
                    }
            elif page_read or "start" in query:
                log_page = tasks_facade.read_task_run_conversation_log_page(
                    pk,
                    task_id,
                    self.team_id,
                    start=query.get("start", 0),
                    limit=query.get("limit"),
                    log_filter=_log_filter(query),
                    viewer=viewer,
                    include_history=include_history,
                )
                log_content = log_page.content if log_page else None
                if log_page is not None:
                    log_headers = {
                        "X-Log-Offset": str(log_page.offset),
                        "X-Log-Count": str(log_page.count),
                        "X-Log-Origin": log_page.origin,
                    }
            else:
                log_content = tasks_facade.read_task_run_conversation_logs(
                    pk, task_id, self.team_id, viewer=viewer, include_history=include_history
                )
        if not page_read:
            with timer("mark_watched"):
                tasks_facade.mark_task_run_stream_watched(pk, task_id, self.team_id)
        if log_content is None:
            raise NotFound()
        if query["view"] == TaskRunLogsView.THREAD:
            with timer("thread_view"):
                log_content = tasks_facade.thread_view_of_log_content(log_content)
        if json_output:
            assert log_page is not None
            response: HttpResponse = JsonResponse(
                {"entries": _log_entry_objects(log_content), "offset": log_page.offset, "count": log_page.count}
            )
        else:
            response = HttpResponse(log_content, content_type="application/jsonl")
        for name, value in log_headers.items():
            response[name] = value
        if log_headers:
            # A cross-origin frontend (standalone OAuth mode) can read only exposed headers, and a page whose
            # headers it cannot read looks like the whole log.
            response["Access-Control-Expose-Headers"] = ", ".join(log_headers)

        response["Cache-Control"] = "no-cache"
        response["Server-Timing"] = timer.to_header_string()
        return response

    @validated_request(
        responses={
            200: OpenApiResponse(
                response=ConnectionTokenResponseSerializer,
                description="Connection token for direct sandbox connection",
            ),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="PostHog Desktop access is required"
            ),
            404: OpenApiResponse(description="Task run not found"),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access could not be verified",
            ),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="Organization reached its PostHog Desktop usage limit",
            ),
        },
        summary="Get sandbox connection token",
        description="Generate a JWT token for direct connection to the sandbox. Valid for 24 hours.",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="connection_token",
        required_scopes=["task:write"],
    )
    def connection_token(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        self._ensure_subscription_owner(task_id, pk)
        if not tasks_facade.task_exempt_from_code_access(task_id, self.team_id) and (
            access_response := code_access_required_response(request, self.organization, task_id=task_id)
        ):
            return access_response
        if limit_response := usage_limit_response(request.user, self.team_id):
            return limit_response
        user = request.user
        token = tasks_facade.create_task_run_connection_token(
            pk, task_id, self.team_id, user_id=user.id, distinct_id=user.distinct_id
        )
        if token is None:
            raise NotFound()
        return Response(ConnectionTokenResponseSerializer({"token": token}).data)

    @validated_request(
        query_serializer=StreamReadTokenQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=StreamReadTokenResponseSerializer,
                description="Run-scoped token for reading the live event stream via the agent-proxy",
            ),
            404: OpenApiResponse(description="Task run not found"),
        },
        summary="Get task run stream read token",
        description=(
            "Generate a run-scoped JWT that authorizes reading this task run's live event stream via the agent-proxy. "
            "A run that keeps only a short live tail in Redis is routed to the proxy only when the client sets "
            "resync=true, meaning it rebuilds from the durable run log when the proxy reports a trimmed cursor."
        ),
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="stream_token",
        required_scopes=["task:read"],
    )
    def stream_token(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        with _run_context_denied():
            tasks_facade.check_task_run_history_context(pk, task_id, self.team_id, viewer=self._log_context_viewer())
        stream_info = tasks_facade.get_task_run_stream_info(pk, task_id, self.team_id)
        token = tasks_facade.create_task_run_stream_read_token(pk, task_id, self.team_id)
        if stream_info is None or token is None:
            raise NotFound()
        client_can_resync = bool(getattr(request, "validated_query_data", {}).get("resync"))
        thin_tail_withheld = run_stream_thin_tail(stream_info.state) and not client_can_resync
        stream_base_url = None if thin_tail_withheld else tasks_facade.resolve_stream_base_url()
        route: StreamTokenRoute = "thin_tail_withheld"
        if not thin_tail_withheld:
            route = "proxy" if stream_base_url else "django"
        observe_stream_token_routed(stream_info.origin_product, route, client_can_resync)
        return Response(StreamReadTokenResponseSerializer({"token": token, "stream_base_url": stream_base_url}).data)

    @validated_request(
        request_serializer=TaskRunCommandRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunCommandResponseSerializer,
                description="Agent server response",
            ),
            400: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="Invalid command — fatal, do not retry. (Legacy exception: interactive PostHog "
                "Desktop grants still receive the transient `sandbox_not_ready` condition as a 400 for every "
                "method except `credential_response`, because shipped Desktop builds branch on that status; "
                "API callers always get it as a 503.)",
            ),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access is required to message this run's agent, or a "
                "`permission_response` with `confirmPersistentApproval` came from a token without `project:write`",
            ),
            404: OpenApiResponse(description="Task run not found"),
            409: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="Final, do not retry. Task run workflow has ended; `permission_target_ended` for an "
                "ended approval target; `run_ended` when the run is completed, failed, or cancelled and its "
                "sandbox is cleaned up — unlike `sandbox_not_ready`, nothing will ever come up",
            ),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="Organization reached its PostHog Desktop usage limit",
            ),
            502: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Agent server unreachable"),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="Transient, retry after `Retry-After` until the request you are answering expires. "
                "Code `sandbox_not_ready`: the run is still live but its sandbox's command channel is not "
                "reachable yet — the usual answer to a command sent as soon as the run asks for one, such as a "
                "credential_response (a 409 `run_ended` ends that loop). Code `agent_session_not_ready`: approval "
                "rejected before execution while the agent starts. Or PostHog Desktop access could not be verified.",
            ),
        },
        summary="Send command to task run",
        description="Queue user_message JSON-RPC commands through the task workflow and forward sandbox control "
        "commands to the agent server. Supports user_message, cancel, close, permission_response, "
        "set_config_option, mcp_response, side_question, native Pi RPC commands, and Pi queue operations. "
        "Retry loop: a 503 is transient (sandbox_not_ready means the command arrived before the live "
        "run's command channel came up; agent_session_not_ready means an approval was rejected before "
        "execution while the agent starts) — retry it until the request you are answering expires. "
        "A 502 (agent server unreachable) or 504 (agent server timed out) means delivery is unknown; "
        "retry only when the command method is safe to retry. A 409 run_ended is final: the run is over "
        "and its sandbox is gone. "
        "HTTP 200 preserves JSON-RPC errors; permission acceptance requires result.resolved=true.",
        strict_request_validation=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="command",
        required_scopes=["task:write"],
    )
    def command(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        method = request.validated_data["method"]
        if method not in {"cancel", "close", "credential_response"}:
            self._ensure_subscription_owner(task_id, pk)
        if method == "credential_response":
            run = tasks_facade.get_task_run_detail(pk, task_id, self.team_id)
            # Only Claude tokens travel through the relay. Codex runs fetch theirs from the server.
            if (
                run is None
                or is_sandbox_oauth_request(request)
                or run.state.get("claude_subscription_user_id") != self._user_id()
            ):
                raise PermissionDenied("Only the user who started this run can send a Claude token.")
        # Steering an analysis run spends model tokens on a task whose generations are excluded
        # from the customer's rollup, so these are the reuse path the one-shot rule closes. Cancel
        # and the agent's own operations stay open.
        if method in _HUMAN_STEERING_COMMAND_METHODS and (
            one_shot_response := self._one_shot_analysis_response(task_id)
        ):
            return one_shot_response
        task_runtime = tasks_facade.task_runtime(task_id, self.team_id, self._user_id(), for_control=True)
        if (
            method.startswith("pi/") or method in {"queue_get", "queue_clear"}
        ) and task_runtime != tasks_facade.TaskRuntime.PI:
            return Response(
                TaskRunErrorResponseSerializer({"error": "Pi commands require a Pi task."}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if task_runtime == tasks_facade.TaskRuntime.PI and method not in {
            "user_message",
            "cancel",
            "permission_response",
            "set_config_option",
            "pi/rpc",
            "queue_get",
            "queue_clear",
        }:
            return Response(
                TaskRunErrorResponseSerializer({"error": f"{method} is not supported for Pi tasks."}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        request_id = request.validated_data.get("id")
        params = request.validated_data.get("params")

        if method == "permission_response" and params.get("confirmPersistentApproval") is True:
            # The sandbox saves this MCP tool approval with the run's own token, so the caller's
            # token must be able to change tool approvals itself.
            held_scopes = get_authenticator_scopes(request.successful_authenticator)
            if (
                held_scopes is not None
                and "*" not in held_scopes
                and scopes_missing_after_legacy_fallback(request, self, held_scopes, ["project:write"])
            ):
                raise InsufficientScope(["project:write"])

        if method in _HUMAN_STEERING_COMMAND_METHODS and tasks_facade.task_run_awaits_report_activation(
            pk, task_id, self.team_id
        ):
            return Response(
                TaskRunErrorResponseSerializer({"error": tasks_facade.REPORT_WARM_RUN_NOT_ACTIVATED}).data,
                status=status.HTTP_409_CONFLICT,
            )

        if _command_starts_a_turn(method, params):
            try:
                tasks_facade.check_wake_by_task_id(task_id, source="command")
            except tasks_facade.TaskDoneError:
                return _task_done_response()

        # A side question drives the agent and spends model tokens on the caller's behalf. Unlike
        # user_message below, it has no Inbox surface to exempt, so every caller takes both gates.
        if method == "side_question":
            if access_response := code_access_required_response(request, self.organization, posthog_ai_task_id=task_id):
                return access_response
            if limit_response := usage_limit_response(request.user, self.team_id):
                return limit_response

        if method in {"user_message", "permission_response", "mcp_response"}:
            # Inbox discussion tasks are server-verifiable policy exemptions. Permission responses
            # preserve an active sandbox during resolution failures, but known denials still block.
            if not tasks_facade.task_exempt_from_code_access(task_id, self.team_id) and (
                access_response := code_access_required_response(
                    request,
                    self.organization,
                    task_id=task_id,
                    fail_open_on_resolution_error=method == "permission_response",
                )
            ):
                return access_response

        if method == "user_message":
            if request_id is None:
                request_id = str(uuid4())
            command_params = dict(params or {})
            artifact_ids = command_params.pop("artifact_ids", [])
            if artifact_ids:
                missing_artifact_ids, found = tasks_facade.validate_task_run_artifact_ids(
                    pk, task_id, self.team_id, artifact_ids=artifact_ids
                )
                if not found:
                    raise NotFound()
                if missing_artifact_ids:
                    return Response(
                        {
                            "error": "Some artifact_ids are invalid for this run",
                            "missing_artifact_ids": missing_artifact_ids,
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            try:
                signal_result = tasks_facade.signal_task_run_user_message(
                    pk,
                    task_id,
                    self.team_id,
                    content=command_params.get("content"),
                    artifact_ids=artifact_ids,
                    actor_user_id=request.user.id,
                    message_id=str(request_id) if request_id is not None else None,
                    steer=command_params.get("steer", False),
                )
            except ComputeBillingLimitExceeded as error:
                return compute_quota_limit_response(error.reason)
            except tasks_facade.TaskDoneError:
                return _task_done_response()
            except tasks_facade.TaskRunAlreadyLiveError:
                return _run_in_progress_response()
            except Exception:
                logger.warning("Failed to queue user message for task run %s", pk)
                return Response(
                    TaskRunErrorResponseSerializer(
                        {"error": "Failed to queue user message for task run", "id": request_id}
                    ).data,
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            if signal_result is None:
                raise NotFound()
            if signal_result is False:
                return Response(
                    TaskRunErrorResponseSerializer({"error": "Task run workflow has ended"}).data,
                    status=status.HTTP_409_CONFLICT,
                )

            self._record_person_turn(request, task_id)

            # A warm Run has now received a human message — drop the warm flag so the warm-pool cap
            # (see products/tasks/backend/logic/services/warm.py) stops counting it. No-op for Runs
            # that were never warm; best-effort, since a failure only over-counts the pool until terminal.
            try:
                tasks_facade.activate_warm_task_run(pk)
            except Exception:
                logger.warning("Failed to clear await_user_message for task run %s", pk)

            response_payload: dict[str, Any] = {
                "jsonrpc": request.validated_data["jsonrpc"],
                "result": {"queued": True},
            }
            if request_id is not None:
                response_payload["id"] = request_id
            return Response(TaskRunCommandResponseSerializer(response_payload).data)

        if method == "pi/rpc":
            inner_command = params.get("command") if isinstance(params, dict) else None
            inner_type = inner_command.get("type") if isinstance(inner_command, dict) else None
            if (
                inner_type
                not in {
                    "abort",
                    "abort_bash",
                    "get_available_models",
                    "get_available_thinking_levels",
                    "get_commands",
                    "get_entries",
                    "get_session_stats",
                    "get_state",
                }
                and not tasks_facade.task_exempt_from_code_access(task_id, self.team_id)
                and (
                    access_response := code_access_required_response(
                        request,
                        self.organization,
                        task_id=task_id,
                        fail_open_on_resolution_error=inner_type in {"permission_response", "mcp_permission_response"},
                    )
                )
            ):
                return access_response

        if method == "set_config_option" and params.get("configId") == "model":
            model = params.get("value")
            model_error = (
                "This run's gateway token does not allow that model."
                if tasks_facade.task_run_model_outside_gateway_pin(pk, task_id, self.team_id, model)
                else get_model_access_error(model, distinct_id=request.user.distinct_id)
            )
            if model_error:
                return Response(
                    TaskRunErrorResponseSerializer({"error": model_error}).data,
                    status=status.HTTP_400_BAD_REQUEST,
                )

        connection = tasks_facade.get_task_run_sandbox_connection(
            pk, task_id, self.team_id, user_id=request.user.id, distinct_id=request.user.distinct_id
        )
        if connection is None:
            raise NotFound()

        if method == "permission_response":
            try:
                tasks_facade.validate_permission_response_target(pk, task_id, self.team_id)
            except tasks_facade.PermissionResponseUnavailable as error:
                return Response(
                    TaskRunErrorResponseSerializer({"code": error.code, "error": str(error)}).data,
                    status=error.status_code,
                )

        if not connection.sandbox_url:
            if connection.run_is_terminal:
                # A completed, failed, or cancelled run's sandbox is cleaned up and never comes
                # back, so this refusal must be final — a retryable status here would tell a
                # client to poll a dead run until its own deadline. 409 matches this endpoint's
                # other "the run is over" refusals; the distinct code lets a client tell "stop"
                # from the transient `sandbox_not_ready` below.
                return Response(
                    TaskRunErrorResponseSerializer(
                        {"code": "run_ended", "error": "This task run has ended and its sandbox is gone"}
                    ).data,
                    status=status.HTTP_409_CONFLICT,
                )
            not_ready_body = TaskRunErrorResponseSerializer(
                {
                    "type": "runtime_unavailable",
                    "code": "sandbox_not_ready",
                    "error": "No active sandbox for this task run",
                }
            ).data
            # Shipped PostHog Desktop builds recognise this condition only as a 400
            # (isNoActiveSandboxError gates its startup wait-and-retry on that status), so an
            # interactive Desktop grant keeps the legacy status. Current Desktop accepts either;
            # drop this carve-out once pre-503 builds age out.
            # Desktop's credential relay retries a 503 and gives up on a 400, so it gets the 503.
            if (
                method != "credential_response"
                and get_task_client_provenance(request) is tasks_facade.TaskClientProvenance.POSTHOG_DESKTOP
            ):
                return Response(not_ready_body, status=status.HTTP_400_BAD_REQUEST)
            # 503, not 400, for everyone else: the sandbox registers its command channel a
            # moment after it starts emitting events, so a command sent promptly — a
            # credential_response answering the sandbox's own credential_request being the
            # canonical case — reliably arrives here first. That is a transient server-side
            # condition, and returning it as a 400 made correctly-behaving clients (which treat
            # 4xx as fatal) give up with most of the request's expiry window still left.
            return Response(
                not_ready_body,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Retry-After": "2"},
            )

        if not self._is_valid_sandbox_url(connection.sandbox_url):
            # The URL is in the log line on purpose: it is what the allowlist judged, and
            # without it a block cannot be diagnosed from logs. It carries no credential —
            # sandbox auth travels separately, attached per request.
            logger.warning(f"Blocked request to disallowed sandbox URL for task run {pk}: {connection.sandbox_url}")
            return Response(
                TaskRunErrorResponseSerializer({"error": "Invalid sandbox URL"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )

        command_payload: dict = {
            "jsonrpc": request.validated_data["jsonrpc"],
            "method": method,
        }
        if params:
            command_params = dict(params)
            if command_params:
                command_payload["params"] = command_params
        if request_id is not None:
            command_payload["id"] = request_id

        try:
            agent_response = self._proxy_command_to_agent_server(
                sandbox_url=connection.sandbox_url,
                connection_token=connection.connection_token,
                sandbox_connect_token=connection.sandbox_connect_token,
                payload=command_payload,
                sandbox_token_param=connection.sandbox_token_param,
            )

            try:
                response_data = agent_response.json()
            except ValueError:
                if agent_response.ok:
                    raise
                response_data = {}
            success = agent_response.ok
            if method == "permission_response":
                success = tasks_facade.classify_permission_response(
                    pk, task_id, self.team_id, status_code=agent_response.status_code, data=response_data
                )
            tasks_facade.capture_relay_command_telemetry(
                pk, task_id, self.team_id, method=method, params=params, success=success
            )
            if (success and method == "permission_response") or (
                agent_response.ok and self._is_pi_person_answer(method, params, response_data)
            ):
                self._record_person_turn(request, task_id)
            if agent_response.ok:
                tasks_facade.signal_task_run_client_activity(pk, task_id, self.team_id)
                return Response(response_data)

            error_body = response_data if isinstance(response_data, dict) else {}

            if agent_response.status_code == 401:
                error_msg = error_body.get("error", "Agent server authentication failed")
                logger.warning(f"Agent server auth failed for task run {pk}: {error_msg}")
            elif agent_response.status_code == 400:
                error_msg = error_body.get("error", "Agent server rejected the command")
                logger.warning(f"Agent server rejected command for task run {pk}: {error_msg}")
            else:
                error_msg = error_body.get("error", f"Agent server returned {agent_response.status_code}")

            return Response(
                TaskRunErrorResponseSerializer({"error": error_msg}).data,
                status=status.HTTP_502_BAD_GATEWAY,
            )

        except tasks_facade.PermissionResponseUnavailable as error:
            tasks_facade.capture_relay_command_telemetry(
                pk, task_id, self.team_id, method=method, params=params, success=False
            )
            return Response(
                TaskRunErrorResponseSerializer({"code": error.code, "error": str(error)}).data,
                status=error.status_code,
            )
        except http_requests.ConnectionError:
            logger.warning(f"Agent server unreachable for task run {pk}")
            tasks_facade.capture_relay_command_telemetry(
                pk, task_id, self.team_id, method=method, params=params, success=False
            )
            return Response(
                TaskRunErrorResponseSerializer({"error": "Agent server is not reachable"}).data,
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except http_requests.Timeout:
            logger.warning(f"Agent server request timed out for task run {pk}")
            tasks_facade.capture_relay_command_telemetry(
                pk, task_id, self.team_id, method=method, params=params, success=False
            )
            return Response(
                TaskRunErrorResponseSerializer({"error": "Agent server request timed out"}).data,
                status=status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except Exception:
            logger.exception(f"Failed to proxy command to agent server for task run {pk}")
            tasks_facade.capture_relay_command_telemetry(
                pk, task_id, self.team_id, method=method, params=params, success=False
            )
            return Response(
                TaskRunErrorResponseSerializer({"error": "Failed to send command to agent server"}).data,
                status=status.HTTP_502_BAD_GATEWAY,
            )

    @staticmethod
    def _is_pi_person_answer(method: str, params: object, response_data: object) -> bool:
        command = params.get("command") if method == "pi/rpc" and isinstance(params, dict) else None
        if not isinstance(command, dict) or not isinstance(response_data, dict) or "error" in response_data:
            return False
        if command.get("type") == "mcp_permission_response":
            return True
        return command.get("type") == "extension_ui_response" and ("confirmed" in command or "value" in command)

    def _record_person_turn(self, request: Request, task_id: str) -> None:
        if request.headers.get("X-PostHog-Client-Platform") == "mobile":
            tasks_facade.record_task_mobile_pickup(task_id=task_id, team_id=self.team_id, user_id=self._user_id())
        tasks_facade.record_task_client(
            task_id=task_id, team_id=self.team_id, client=get_task_client_provenance(request)
        )

    @staticmethod
    def _is_valid_sandbox_url(url: str) -> bool:
        """Validate sandbox URL against allowlist to prevent SSRF.

        Only allows:
        - http://localhost:{port} (Docker sandboxes)
        - http://127.0.0.1:{port} (Docker sandboxes)
        - https://*.modal.run (Modal sandboxes)
        - https://*.modal.host (Modal connect token sandboxes)
        - the exact https origin of settings.HOGLAND_API_URL (hogland box proxy)
        """
        from urllib.parse import urlparse

        try:
            parsed = urlparse(url)
        except Exception:
            return False

        if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1"):
            return True

        if (
            parsed.scheme == "https"
            and parsed.hostname
            and (parsed.hostname.endswith(".modal.run") or parsed.hostname.endswith(".modal.host"))
        ):
            return True

        # Hogland is one configured origin, so delegate to the same exact-origin gate
        # (https + host + port) that authorizes attaching the hogland bearer. One gate
        # for both decisions means a URL this allowlist admits as hogland is always a
        # URL the bearer may travel to, and vice versa — the previous inline check
        # compared the hostname only, so it was slightly wider than the bearer gate.
        return tasks_facade.is_hogland_sandbox_url(url)

    @staticmethod
    def _proxy_command_to_agent_server(
        sandbox_url: str,
        connection_token: str | None,
        sandbox_connect_token: str | None,
        payload: dict,
        sandbox_token_param: str = "_modal_connect_token",
    ) -> http_requests.Response:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {connection_token}",
        }

        command_url = f"{sandbox_url.rstrip('/')}/command"

        # Tunnel/proxy tokens use Authorization: Bearer at the provider edge,
        # which conflicts with the JWT auth the agent server expects.
        # Pass the provider token as a query parameter instead so both
        # auth mechanisms can coexist (Modal: _modal_connect_token; hogland: token).
        params = {}
        if sandbox_connect_token:
            params[sandbox_token_param] = sandbox_connect_token

        request_kwargs: dict[str, Any] = {
            "json": payload,
            "headers": headers,
            "params": params,
            "timeout": 5 if payload.get("method") == "credential_response" else 600,
            "allow_redirects": payload.get("method") != "credential_response",
        }

        if tasks_facade.is_hogland_sandbox_url(sandbox_url):
            # In-cluster DNS answers for the hogland host with a private address, and the
            # egress proxy answers 407 for it — so bypass HTTP(S)_PROXY for this one
            # exact origin, the same way agent_command.send_agent_command does. Redirects are
            # disabled outright (rather than validated against the allowlist) because this
            # transport already skips the egress proxy that would otherwise constrain where a
            # followed redirect could reach from the web pod.
            request_kwargs["allow_redirects"] = False
            with internal_requests_session() as session:
                return session.post(command_url, **request_kwargs)

        return http_requests.post(command_url, **request_kwargs)

    @validated_request(
        query_serializer=TaskRunSessionLogsQuerySerializer,
        responses={
            200: OpenApiResponse(description="Filtered log events as JSON array"),
            404: OpenApiResponse(description="Task run not found"),
        },
        summary="Get filtered task run session logs",
        description="Fetch session log entries for a task run with optional filtering by timestamp, event type, and limit.",
        deprecated=True,
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="session_logs",
        required_scopes=["task:read"],
    )
    def session_logs(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        timer = ServerTimingsGathered()

        with timer("s3_read"), _run_context_denied():
            log_content = tasks_facade.read_task_run_logs(pk, task_id, self.team_id, viewer=self._log_context_viewer())
        if log_content is None:
            raise NotFound()

        params = request.validated_query_data
        with timer("filter"):
            page = tasks_facade.page_log_objects(
                log_content,
                offset=params["offset"],
                limit=params["limit"],
                log_filter=_log_filter(params),
                max_bytes=SESSION_LOG_PAGE_MAX_BYTES,
            )

        has_more = params["offset"] + len(page.entries) < page.matching_count

        response = JsonResponse(page.entries, safe=False)
        response["X-Total-Count"] = str(page.total_count)
        response["X-Filtered-Count"] = str(page.matching_count)
        response["X-Matching-Count"] = str(page.matching_count)
        response["X-Has-More"] = "true" if has_more else "false"
        response["Cache-Control"] = "no-cache"
        response["Server-Timing"] = timer.to_header_string()
        return response

    @validated_request(
        responses={
            200: OpenApiResponse(response=TaskRunDetailSerializer, description="Run resumed in cloud"),
            400: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Run already active or workflow failed"
            ),
            403: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access is required",
            ),
            409: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="The task is done, or it already has a run in progress",
            ),
            429: OpenApiResponse(
                response=TaskRunErrorResponseSerializer, description="Team is over its posthog_code usage limit"
            ),
            503: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="PostHog Desktop access could not be verified",
            ),
        },
        summary="Resume task run in cloud",
        description="Resume an existing task run in a cloud sandbox. Terminates any existing workflow and starts a new one.",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="resume_in_cloud",
        required_scopes=["task:write"],
    )
    def resume_in_cloud(self, request, pk=None, **kwargs):
        if is_sandbox_origin_request(request):
            return _sandbox_run_disabled_response()
        task_id = self._ensure_task_accessible()
        _reject_scout_trial_run_creation(task_id, self.team_id)
        if tasks_facade.get_task_run_detail(pk, task_id, self.team_id) is None:
            raise NotFound()
        if tasks_facade.get_task_run_source(pk, task_id, self.team_id) == RunSource.AGENT and not _agent_run_enabled(
            request, self.team
        ):
            return _agent_run_disabled_response()
        if access_response := self._cloud_run_access_response(task_id):
            return access_response

        if one_shot_response := self._one_shot_analysis_response(task_id):
            return one_shot_response
        outcome, run, _ = tasks_facade.resume_task_run_in_cloud(pk, task_id, self.team_id, self._user_id())
        if outcome == "not_found":
            raise NotFound()
        if (refusal := _wake_refusal_response(outcome)) is not None:
            return refusal
        if outcome == "already_active":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Run is already active in cloud"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "not_cloud":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Only cloud runs can be resumed in cloud"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "ownership_changed":
            return Response(
                TaskRunErrorResponseSerializer(
                    {"error": "This run belongs to a previous task owner. Start a new run instead."}
                ).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "invalid_origin":
            return Response(
                TaskRunErrorResponseSerializer(
                    {
                        "type": "validation_error",
                        "code": "invalid_input",
                        "detail": "This task uses an unsupported origin. Start it locally or create a new task to run it in the cloud.",
                        "attr": "origin_product",
                    }
                ).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome.startswith("auth_error:"):
            detail = outcome.split(":", 1)[1]
            return Response(
                {
                    "type": "validation_error",
                    "code": "github_authorization_required",
                    "detail": detail,
                    "attr": "pr_authorship_mode",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == "workflow_failed":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Failed to start cloud workflow"}).data,
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if request.headers.get("X-PostHog-Client-Platform") == "mobile":
            tasks_facade.record_task_mobile_pickup(task_id=task_id, team_id=self.team_id, user_id=self._user_id())
        return Response(TaskRunDetailSerializer(run).data)

    @staticmethod
    def _format_sse_event(data: dict, *, event_id: str | None = None, event_name: str | None = None) -> bytes:
        parts: list[str] = []
        if event_name:
            parts.append(f"event: {event_name}")
        if event_id:
            parts.append(f"id: {event_id}")
        parts.append(f"data: {json.dumps(data)}")
        return ("\n".join(parts) + "\n\n").encode()

    @extend_schema(
        description=(
            "Server-Sent Events stream of task run events. Events carry an `id:` line "
            "(a Redis stream id, or a synthetic `log-<n>` id during backlog replay) usable as a "
            "resume cursor.\n\n"
            f"The server caps each connection at {TASK_RUN_STREAM_CONNECTION_MAX_SECONDS} seconds: it emits "
            '`event: end` with `data: {"type": "rotated"}` and closes. This does NOT mean the run '
            "finished — reconnect with the `Last-Event-ID` header set to the last received event id to "
            "resume. Only treat the stream as complete when the run itself "
            "reaches a terminal status.\n\n"
            "Resume guarantees cover mirrored events only: on runs where live mirroring is "
            "presence-gated, events produced while no viewer was connected are not in the live stream. "
            "Reload the run's session logs to recover the agent's output; run-state and progress "
            "frames are not in those logs, so refetch the run itself for its current state.\n\n"
            "On runs with durable backlog serving, a connection without `Last-Event-ID` first replays "
            "history from the run log under synthetic `log-<n>` event ids, then attaches the live "
            "stream, skipping live entries the backlog already covered. Reconnecting with a `log-<n>` "
            "id resumes the backlog replay from that point; reconnecting with a Redis id resumes the "
            "live stream, may re-deliver a few events already served as backlog frames, and falls back "
            "to a full backlog replay when the resume point was trimmed or the stream expired. Runs "
            "whose log exceeds the backlog byte cap skip the replay and serve only the recent live "
            "window. When the backlog is temporarily unavailable (a storage read failure, or a worker "
            "at its concurrent replay budget), the stream emits an `event: error` frame and closes; "
            "reconnect with the same cursor to retry. Treat delivery as at-least-once across "
            "reconnects.\n\n"
            "`?start=latest` consumers must also carry `Last-Event-ID` across reconnects: reconnecting "
            "without it re-resolves to the then-current latest event, silently skipping anything published "
            "while disconnected.\n\n"
            "**SDK consumers**: do not call the generated fetch wrapper for this path — it will buffer "
            "the entire stream. Use the URL builder (`getTasksRunsStreamRetrieveUrl`) with a streaming "
            "`fetch`/`EventSource`-style consumer and the `Last-Event-ID` header instead."
        ),
        parameters=[
            OpenApiParameter(
                name="start",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Set to `latest` to skip the event backlog and only receive events published after connecting.",
            ),
            OpenApiParameter(
                name="Last-Event-ID",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.HEADER,
                required=False,
                description="Resume cursor: the `id:` of the last event received on a previous connection. Events strictly after it are delivered.",
            ),
        ],
        responses={(200, "text/event-stream"): OpenApiTypes.STR},
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="stream",
        required_scopes=["task:read"],
        renderer_classes=[ServerSentEventRenderer],
    )
    def stream(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        stream_info = tasks_facade.get_task_run_stream_info(pk, task_id, self.team_id)
        if stream_info is None:
            raise NotFound()

        stream_key = get_task_run_stream_key(str(stream_info.id))
        use_dedicated_stream = run_uses_dedicated_stream(stream_info.state)
        last_event_id = request.headers.get("Last-Event-ID")
        start_latest = request.GET.get("start") == "latest"
        format_sse_event = self._format_sse_event
        origin_product = stream_info.origin_product
        presence_gated = run_stream_presence_gated(stream_info.state)
        run_is_terminal = stream_info.is_terminal
        run_state_event = stream_info.state_event

        # Thin-tail runs keep only a short live tail in Redis; history is served
        # from the durable run log at connect time, under `log-<n>` event ids.
        # Only cheap resolution happens here — the log read and parse run inside
        # the generator, after SSE admission, off the event loop.
        thin_tail = run_stream_thin_tail(stream_info.state) and not start_latest
        backlog_serve_after: int | None = None
        backlog_logs: list[tasks_facade.TaskRunLog] = []
        viewer = self._log_context_viewer()
        if thin_tail:
            if not last_event_id:
                backlog_serve_after = -1
            else:
                backlog_serve_after = parse_log_cursor(last_event_id)
            with _run_context_denied():
                backlog_logs = tasks_facade.get_task_run_logs(pk, task_id, self.team_id, viewer=viewer) or []
        else:
            with _run_context_denied():
                tasks_facade.check_task_run_history_context(pk, task_id, self.team_id, viewer=viewer)

        async def async_stream() -> AsyncGenerator[bytes]:
            redis_stream = TaskRunRedisStream(stream_key, use_dedicated_stream)
            connection_started_at = asyncio.get_running_loop().time()
            # Default to client_disconnect: any exit that isn't an explicit
            # completion/error/unavailable is the client (or proxy) going away.
            outcome: StreamConnectionOutcome = "client_disconnect"
            # Record opened inside the try so the closed counter only fires when
            # the open succeeded — keeps opened/closed balanced for the
            # active-connections gauge regardless of which increment fails.
            opened = False
            resume_cursor = last_event_id
            serve_after = backlog_serve_after
            backlog_index: TaskRunStreamBacklogIndex | None = None
            backlog_contiguity_pending = False

            try:
                observe_stream_connection_opened(origin_product)
                opened = True
                delay = TASK_RUN_STREAM_WAIT_INITIAL_DELAY_SECONDS
                wait_started_at = asyncio.get_running_loop().time()
                last_keepalive_at = wait_started_at
                await redis_stream.refresh_watched()

                if thin_tail and serve_after is None and resume_cursor:
                    # A Redis-id reconnect whose resume point was trimmed — or
                    # whose stream key expired entirely — would silently skip
                    # the evicted interval; fall back to a full backlog replay
                    # instead (at-least-once, per the endpoint description).
                    # Best-effort: never break the stream.
                    try:
                        stream_exists = await redis_stream.exists()
                        if not stream_exists or await redis_stream.resume_point_trimmed(resume_cursor):
                            observe_stream_resume_gap(origin_product)
                            logger.warning(
                                "task_run_stream_resume_gap",
                                stream_key=stream_key,
                                last_event_id=_log_field(resume_cursor),
                                reason="trimmed" if stream_exists else "expired",
                            )
                            serve_after = -1
                    except Exception:
                        logger.warning("task_run_stream_attach_observe_failed", stream_key=stream_key, exc_info=True)

                if serve_after is not None:
                    resume_cursor = None
                    backlog_reserved = 0
                    try:
                        try:
                            backlog_bytes = await asyncio.to_thread(tasks_facade.get_task_run_log_size, backlog_logs)
                            observe_stream_backlog_bytes(origin_product, backlog_bytes)
                            backlog_oversized = backlog_bytes > settings.TASK_RUN_STREAM_BACKLOG_MAX_BYTES
                            if backlog_oversized:
                                # Parsing a log past the byte cap risks the worker's
                                # memory; degrade to the plain Redis window instead.
                                observe_stream_backlog_oversized(origin_product)
                                logger.warning(
                                    "task_run_stream_backlog_oversized",
                                    stream_key=stream_key,
                                    backlog_bytes=backlog_bytes,
                                )
                                log_content = ""
                            elif not _try_reserve_backlog_bytes(backlog_bytes):
                                # The worker already holds its budget's worth of parsed
                                # logs; refuse this replay so RSS stays bounded no matter
                                # how many connections arrive. Transient — retryable.
                                outcome = "backlog_busy"
                                observe_stream_backlog_throttled(origin_product)
                                logger.warning(
                                    "task_run_stream_backlog_throttled",
                                    stream_key=stream_key,
                                    backlog_bytes=backlog_bytes,
                                )
                                yield format_sse_event({"error": "Backlog busy"}, event_name="error")
                                return
                            else:
                                backlog_reserved = backlog_bytes
                                log_content = await asyncio.to_thread(
                                    tasks_facade.read_task_run_log_content, backlog_logs
                                )
                            backlog_entries, backlog_index = await asyncio.to_thread(_parse_backlog, log_content)
                            del log_content
                        except Exception:
                            outcome = "backlog_error"
                            logger.exception("task_run_stream_backlog_read_failed", stream_key=stream_key)
                            yield format_sse_event({"error": "Backlog unavailable"}, event_name="error")
                            return
                        # An oversized backlog serves nothing, so an empty index would
                        # flag every stamped live entry as a false gap — skip the check.
                        backlog_contiguity_pending = not backlog_oversized
                        if serve_after >= len(backlog_entries):
                            # Cursor beyond the loaded log: not one we issued — replay in full.
                            serve_after = -1
                        backlog_served = 0
                        try:
                            for backlog_position in range(serve_after + 1, len(backlog_entries)):
                                yield format_sse_event(
                                    backlog_entries[backlog_position],
                                    event_id=format_log_cursor(backlog_position),
                                )
                                backlog_served += 1
                                await redis_stream.refresh_watched()
                                now = asyncio.get_running_loop().time()
                                if now - connection_started_at >= TASK_RUN_STREAM_CONNECTION_MAX_SECONDS:
                                    outcome = "rotated"
                                    yield format_sse_event(
                                        TASK_RUN_STREAM_ROTATED_PAYLOAD,
                                        event_name=TASK_RUN_STREAM_END_EVENT_NAME,
                                    )
                                    return
                        finally:
                            # In a finally so a client that goes away mid-replay still
                            # counts the frames it was sent.
                            observe_stream_backlog_served(origin_product, backlog_served)
                        backlog_entries.clear()
                    finally:
                        # Covers every exit — replay done, rotation, read failure,
                        # client disconnect mid-replay — so the budget never leaks.
                        if backlog_reserved:
                            _release_backlog_bytes(backlog_reserved)

                waited_for_stream = False
                while not await redis_stream.exists():
                    if run_is_terminal:
                        outcome = "drained"
                        yield format_sse_event(run_state_event)
                        yield format_sse_event({"status": "complete"}, event_name=TASK_RUN_STREAM_COMPLETE_EVENT_NAME)
                        return
                    waited_for_stream = True
                    if presence_gated:
                        break
                    now = asyncio.get_running_loop().time()
                    await redis_stream.refresh_watched()
                    if now - wait_started_at >= TASK_RUN_STREAM_WAIT_TIMEOUT_SECONDS:
                        outcome = "unavailable"
                        yield format_sse_event({"error": "Stream not available"}, event_name="error")
                        return

                    if now - last_keepalive_at >= TASK_RUN_STREAM_KEEPALIVE_INTERVAL_SECONDS:
                        last_keepalive_at = now
                        yield format_sse_event(
                            TASK_RUN_STREAM_KEEPALIVE_PAYLOAD,
                            event_name=TASK_RUN_STREAM_KEEPALIVE_EVENT_NAME,
                        )

                    await asyncio.sleep(delay)
                    delay = min(
                        delay + TASK_RUN_STREAM_WAIT_DELAY_INCREMENT_SECONDS,
                        TASK_RUN_STREAM_WAIT_MAX_DELAY_SECONDS,
                    )

                # Only reconnects (Last-Event-ID set) can suffer a trimmed resume
                # point, and that's the only case where stream depth vs the trim
                # cap is interesting — so skip the extra Redis reads on fresh
                # connects. Best-effort: never break the stream.
                if resume_cursor:
                    try:
                        observe_stream_length_on_connect(await redis_stream.get_length())
                        if await redis_stream.resume_point_trimmed(resume_cursor):
                            observe_stream_resume_gap(origin_product)
                            logger.warning(
                                "task_run_stream_resume_gap",
                                stream_key=stream_key,
                                last_event_id=_log_field(resume_cursor),
                                reason="trimmed",
                            )
                    except Exception:
                        logger.warning("task_run_stream_attach_observe_failed", stream_key=stream_key, exc_info=True)

                start_id = resume_cursor or "0"
                if not resume_cursor and start_latest and not waited_for_stream:
                    start_id = await redis_stream.get_latest_stream_id() or "0"
                    backlog_contiguity_pending = False
                try:
                    async for stream_item in redis_stream.read_stream_entries(
                        start_id=start_id,
                        keepalive_interval_seconds=TASK_RUN_STREAM_KEEPALIVE_INTERVAL_SECONDS,
                    ):
                        if stream_item is None:
                            yield format_sse_event(
                                TASK_RUN_STREAM_KEEPALIVE_PAYLOAD,
                                event_name=TASK_RUN_STREAM_KEEPALIVE_EVENT_NAME,
                            )
                        else:
                            event_id, event = stream_item
                            if backlog_contiguity_pending and backlog_index is not None and event.get("event_id"):
                                # Oldest id-carrying live entry: a hole before it means
                                # Redis evicted events whose log batch never landed — the
                                # loss mode thin-tail trimming assumes away. Count it
                                # before rollout.
                                backlog_contiguity_pending = False
                                if backlog_index.has_gap_before(event):
                                    observe_stream_backlog_gap(origin_product)
                                    logger.warning(
                                        "task_run_stream_backlog_gap",
                                        stream_key=stream_key,
                                        event_id=_log_field(event.get("event_id")),
                                        session_update=_log_field(session_update_type(event)),
                                        reason="log_behind_trim",
                                    )
                            if backlog_index is None or not backlog_index.covers(event):
                                yield format_sse_event(event, event_id=event_id)
                        now = asyncio.get_running_loop().time()
                        await redis_stream.refresh_watched()
                        if now - connection_started_at >= TASK_RUN_STREAM_CONNECTION_MAX_SECONDS:
                            outcome = "rotated"
                            # Without this marker a rotation EOF would be
                            # indistinguishable from run completion for API
                            # consumers reading until EOF.
                            yield format_sse_event(
                                TASK_RUN_STREAM_ROTATED_PAYLOAD,
                                event_name=TASK_RUN_STREAM_END_EVENT_NAME,
                            )
                            return
                    outcome = "completed"
                    # read_stream_entries only returns on the completion sentinel; emit an
                    # explicit terminal event so the client stops reconnecting without
                    # consulting run status (a dropped connection never reaches here).
                    yield format_sse_event({"status": "complete"}, event_name=TASK_RUN_STREAM_COMPLETE_EVENT_NAME)
                except TaskRunStreamError as e:
                    outcome = "stream_error"
                    logger.error("TaskRunRedisStream error for stream %s: %s", stream_key, e, exc_info=True)
                    yield format_sse_event({"error": str(e)}, event_name="error")
            finally:
                if opened:
                    duration = asyncio.get_running_loop().time() - connection_started_at
                    observe_stream_connection_closed(origin_product, outcome, duration)

        # Releases the request-thread DB connection (auth, task lookup) before the
        # long-lived stream begins — see sse_streaming_response. The stream body is
        # Redis and object storage only, so it never re-acquires one.
        return sse_streaming_response(
            async_stream() if settings.SERVER_GATEWAY_INTERFACE == "ASGI" else async_to_sync(lambda: async_stream()),
            endpoint="task_run_log",
        )


class TaskRunLivingArtifactViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """
    API for a task run's living artifacts — stable, versioned deliverable handles
    (Slack canvases/messages/files, connected documents) that agents create and edit.
    """

    authentication_classes = [
        SessionAuthentication,
        PersonalAPIKeyAuthentication,
        OAuthAccessTokenAuthentication,
    ]
    permission_classes = [IsAuthenticated, APIScopePermission]
    scope_object = "task"
    http_method_names = ["get", "post", "head", "options"]
    # The artifact registry is small and bounded per task, so the list returns one unpaginated envelope.
    pagination_class = None
    # Fallback for drf-spectacular introspection only; every action declares its own
    # request/response schema via @validated_request.
    serializer_class = TaskRunLivingArtifactResponseSerializer
    _authorized_task_id: str | None = None

    def initial(self, request: Request, *args: object, **kwargs: object) -> None:
        super().initial(request, *args, **kwargs)
        self._authorized_task_id = self._ensure_task_accessible()

    def _task_id(self) -> str:
        task_id = self.kwargs.get("parent_lookup_task_id")
        if not task_id:
            raise NotFound("Task ID is required")
        try:
            UUID(task_id)
        except (ValueError, TypeError):
            raise NotFound("Task not found")
        return task_id

    def _run_id(self) -> str:
        run_id = self.kwargs.get("parent_lookup_run_id")
        if not run_id:
            raise NotFound("Run ID is required")
        try:
            UUID(run_id)
        except (ValueError, TypeError):
            raise NotFound("Run not found")
        return run_id

    def _ensure_task_accessible(self) -> str:
        """Gate access to the parent task, mirroring ``TaskRunViewSet._ensure_task_accessible``."""
        if self._authorized_task_id is not None:
            return self._authorized_task_id
        task_id = self._task_id()
        is_read = self.action in ("metadata", "list", "retrieve", "version_content")
        bypass_visibility = is_read and _can_bypass_visibility(self.request, self.team_id)
        if not tasks_facade.task_accessible_for_run_view(
            task_id,
            self.team_id,
            getattr(self.request.user, "id", None),
            bypass_visibility=bypass_visibility,
            for_control=not is_read,
            sandbox_task_id=_sandbox_bound_task_id(self.request),
            sandbox_request=is_sandbox_oauth_request(self.request),
        ):
            raise NotFound("Task not found")
        if not is_read and not tasks_facade.task_run_matches_current_ownership(self._run_id(), task_id, self.team_id):
            raise NotFound("Task run not found")
        if not run_context.may_read_task_run_context(
            request=self.request, team_id=self.team_id, task_id=task_id, run_id=None
        ):
            raise PermissionDenied("The analytics data in this task run is not available to you.")
        return task_id

    @validated_request(
        responses={
            200: OpenApiResponse(
                response=TaskRunLivingArtifactsResponseSerializer,
                description="Living artifacts registered for this task run",
            ),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="List living artifacts for a task run",
        description="Returns stable, versioned artifact handles created by the run's task.",
        strict_request_validation=True,
        operation_id="tasks_runs_living_artifacts_list",
    )
    def list(self, request, *args, **kwargs):
        task_id = self._ensure_task_accessible()
        artifacts = tasks_facade.list_task_run_living_artifacts(self._run_id(), task_id, self.team_id)
        if artifacts is None:
            raise NotFound()
        serializer = TaskRunLivingArtifactsResponseSerializer({"artifacts": artifacts})
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskRunLivingArtifactCreateRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunLivingArtifactResponseSerializer,
                description="Created living artifact",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid artifact payload"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Create a living artifact for a task run",
        description=(
            "Create a stable, editable artifact handle from direct markdown/text content or an existing run artifact. "
            "Slack adapters deliver into the mapped Slack thread; document artifacts use external connector storage "
            "when available."
        ),
        strict_request_validation=True,
        operation_id="tasks_runs_living_artifacts_create",
    )
    def create(self, request, *args, **kwargs):
        task_id = self._ensure_task_accessible()
        artifact, error = tasks_facade.create_task_run_living_artifact(
            self._run_id(),
            task_id,
            self.team_id,
            artifact=request.validated_data,
            caller_is_agent=is_sandbox_agent_request(request, task_id),
            written_with_open_network=_writer_has_open_network(request, self.team_id),
        )
        if artifact is None and error is None:
            raise NotFound()
        if error is not None:
            return Response(TaskRunErrorResponseSerializer({"error": error}).data, status=status.HTTP_400_BAD_REQUEST)
        serializer = TaskRunLivingArtifactResponseSerializer(artifact)
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskRunLivingArtifactChartRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunLivingArtifactChartResponseSerializer,
                description="Chart rendered and registered as a living artifact",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Render or delivery failed"),
            403: OpenApiResponse(description="Caller may not run queries in this project"),
            404: OpenApiResponse(description="Run not found"),
        },
        summary="Render an insight chart and attach it as a living artifact",
        description=(
            "Renders a PostHog insight (ad-hoc query JSON or a saved insight) to a PNG server-side and registers "
            "it as a slack_file living artifact in one call. Blocks until the render finishes."
        ),
        strict_request_validation=True,
        operation_id="tasks_runs_living_artifacts_chart",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="chart",
        # query:read because the body executes arbitrary insight queries — task:write alone
        # must not become a data-read scope.
        required_scopes=["task:write", "query:read"],
        throttle_classes=[TaskRunChartRenderThrottle],
    )
    def chart(self, request, *args, **kwargs):
        task_id = self._ensure_task_accessible()
        run_id = self._run_id()
        # Refuse unknown runs before the expensive render, like every sibling action does.
        if not tasks_facade.task_run_exists(run_id, task_id, self.team_id):
            raise NotFound()
        name = request.validated_data["name"]
        query = request.validated_data.get("query")
        started = perf_counter()

        def capture_render(*, failure_reason: str | None = None, export_asset_id: int | None = None) -> None:
            raw_source = query.get("source") if isinstance(query, dict) else None
            source: dict = raw_source if isinstance(raw_source, dict) else {}
            posthoganalytics.capture(
                distinct_id=str(getattr(request.user, "distinct_id", None) or self.team.uuid),
                event="task_chart_render_failed" if failure_reason else "task_chart_render_succeeded",
                properties={
                    "task_id": task_id,
                    "run_id": run_id,
                    "source": "query" if query is not None else "insight",
                    "insight_id": request.validated_data.get("insight_id"),
                    "query_kind": source.get("kind"),
                    "display": next(
                        (f["display"] for f in source.values() if isinstance(f, dict) and f.get("display")), None
                    ),
                    "duration_ms": round((perf_counter() - started) * 1000, 2),
                    "failure_reason": failure_reason,
                    "export_asset_id": export_asset_id,
                },
                groups=groups(self.organization, self.team),
            )

        if query is not None:
            # Only InsightVizNode renders a chart deterministically; QuerySchemaRoot
            # also admits kinds that render as table dumps or nothing.
            if not isinstance(query, dict) or query.get("kind") != "InsightVizNode":
                capture_render(failure_reason="unsupported_query")
                return Response(
                    TaskRunErrorResponseSerializer(
                        {
                            "error": "Only insight queries wrapped in an InsightVizNode can be charted — "
                            "SQL and table queries are not supported yet"
                        }
                    ).data,
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                # upgrade() only mutates nested nodes in place, so a migrated root must be bound
                # or we'd validate one shape and render another.
                query = upgrade(query)
                QuerySchemaRoot.model_validate(query)
            except (pydantic.ValidationError, TypeError, KeyError, ValueError):
                capture_render(failure_reason="invalid_query")
                return Response(
                    TaskRunErrorResponseSerializer({"error": "Invalid insight query"}).data,
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # query:read only gates tokens — session auth skips scopes entirely, and the facade's
            # object-level check covers insight_id, not an ad-hoc export_context.
            if not self.user_access_control.check_access_level_for_resource("query", "viewer"):
                raise PermissionDenied("You do not have permission to run queries in this project")
        if not isinstance(request.user, User):
            # Scoped-token auth guarantees a real user; the facade's access checks need one.
            raise NotAuthenticated()
        try:
            asset, png = render_png_export(
                team=self.team,
                created_by=request.user,
                export_context={"source": query} if query is not None else None,
                insight_id=request.validated_data.get("insight_id"),
            )
        except ValueError as e:
            capture_render(failure_reason="invalid_request")
            return Response(TaskRunErrorResponseSerializer({"error": str(e)}).data, status=status.HTTP_400_BAD_REQUEST)
        if png is None:
            # asset.exception is a raw str(e) and the agent relays this field into Slack, so keep
            # the pipeline internals in the log.
            logger.warning("Chart render failed for asset %s on team %s: %s", asset.id, self.team_id, asset.exception)
            capture_render(failure_reason="render_failed", export_asset_id=asset.id)
            return Response(
                TaskRunErrorResponseSerializer({"error": "Chart render failed"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Store a reference, not a url: the delivery token authenticates anonymously and
        # bypasses the org's publicly-shared-resources setting, while metadata is readable by
        # anyone with task:read. Slack delivery mints the url from this id when it posts.
        # It lands in a dedicated column, not metadata, so the generic create/edit actions
        # (whose metadata is writable by anyone with task:write) can never set it.
        url = self._chart_url(query, asset)
        chart_metadata: dict = {}
        if url:
            chart_metadata["posthog_url"] = url
        artifact, error = tasks_facade.create_task_run_living_artifact(
            run_id,
            task_id,
            self.team_id,
            caller_is_agent=is_sandbox_agent_request(request, task_id),
            written_with_open_network=_writer_has_open_network(request, self.team_id),
            artifact={
                "name": self._with_png_extension(name),
                "artifact_type": TaskArtifactType.FILE,
                "adapter": TaskArtifactAdapter.SLACK_FILE,
                "content_type": "image/png",
                "content_bytes": png,
                "metadata": chart_metadata,
                "export_asset_id": asset.id,
            },
        )
        if artifact is None and error is None:
            raise NotFound()
        if error is not None:
            # The render already persisted the export; without this it would sit
            # orphaned until its own six-month expiry instead of being cleaned up now.
            asset.delete()
            capture_render(failure_reason="artifact_create_failed")
            return Response(TaskRunErrorResponseSerializer({"error": error}).data, status=status.HTTP_400_BAD_REQUEST)
        capture_render(export_asset_id=asset.id)
        serializer = TaskRunLivingArtifactChartResponseSerializer(
            {"artifact": artifact, "export_asset_id": asset.id, "url": url}
        )
        return Response(serializer.data)

    @staticmethod
    def _with_png_extension(name: str) -> str:
        base, ext = os.path.splitext(name)
        return name if ext.lower() == ".png" else f"{base or name}.png"

    def _chart_url(self, query: dict | None, asset: "ExportedAsset") -> str | None:
        if query is not None:
            # absolute_uri rejects the %5C that json.dumps escapes produce, so append the payload
            # after resolving the path (same shape as data_catalog's _deep_link).
            return absolute_uri(f"/project/{self.team_id}/insights/new") + f"#q={quote(json.dumps(query))}"
        if asset.insight_id and asset.insight:
            return absolute_uri(f"/project/{self.team_id}/insights/{asset.insight.short_id}")
        return None

    @validated_request(
        responses={
            200: OpenApiResponse(
                response=TaskRunLivingArtifactOpenResponseSerializer,
                description="Living artifact with current readable content",
            ),
            404: OpenApiResponse(description="Living artifact not found"),
        },
        summary="Open a living artifact for a task run",
        description="Return a stable living artifact handle and the current content when the adapter supports reads.",
        strict_request_validation=True,
        operation_id="tasks_runs_living_artifacts_open",
    )
    def retrieve(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        artifact = tasks_facade.get_task_run_living_artifact(self._run_id(), task_id, self.team_id, artifact_id=pk)
        if artifact is None:
            raise NotFound()
        serializer = TaskRunLivingArtifactOpenResponseSerializer(artifact)
        return Response(serializer.data)

    @validated_request(
        request_serializer=TaskRunLivingArtifactEditRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TaskRunLivingArtifactResponseSerializer,
                description="Updated living artifact",
            ),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Invalid artifact update"),
            404: OpenApiResponse(description="Living artifact not found"),
        },
        summary="Edit a living artifact for a task run",
        description="Commit a new version to an existing living artifact handle.",
        strict_request_validation=True,
        operation_id="tasks_runs_living_artifacts_edit",
    )
    @action(detail=True, methods=["post"], url_path="edit", required_scopes=["task:write"])
    def edit(self, request, pk=None, **kwargs):
        task_id = self._ensure_task_accessible()
        artifact, error = tasks_facade.edit_task_run_living_artifact(
            self._run_id(),
            task_id,
            self.team_id,
            caller_is_agent=is_sandbox_agent_request(request, task_id),
            written_with_open_network=_writer_has_open_network(request, self.team_id),
            artifact_id=pk,
            content=request.validated_data.get("content"),
            content_bytes=request.validated_data.get("content_bytes"),
            content_type=request.validated_data.get("content_type"),
            source_artifact_id=request.validated_data.get("source_artifact_id"),
            source_storage_path=request.validated_data.get("source_storage_path"),
            name=request.validated_data.get("name"),
            metadata=request.validated_data.get("metadata"),
        )
        if artifact is None and error is None:
            raise NotFound()
        if error == "not_found":
            raise NotFound()
        if error is not None:
            return Response(TaskRunErrorResponseSerializer({"error": error}).data, status=status.HTTP_400_BAD_REQUEST)
        serializer = TaskRunLivingArtifactResponseSerializer(artifact)
        return Response(serializer.data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "version",
                OpenApiTypes.INT,
                OpenApiParameter.PATH,
                description="Version number of the living artifact, as listed in its versions.",
            ),
            OpenApiParameter(
                "download",
                OpenApiTypes.BOOL,
                OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Set to true to save the version. A stored file then redirects to a short-lived presigned "
                    "URL, so a large file never passes through the app. Leave unset for an inline preview."
                ),
            ),
        ],
        responses={
            (200, "application/octet-stream"): OpenApiResponse(
                response=OpenApiTypes.BINARY,
                description="Version content, with the content type the version was saved with",
            ),
            302: OpenApiResponse(description="With download=true, a redirect to a presigned URL for the stored file"),
            400: OpenApiResponse(response=TaskRunErrorResponseSerializer, description="Unable to read the version"),
            404: OpenApiResponse(description="Living artifact or version not found, or the version keeps no content"),
            413: OpenApiResponse(
                response=TaskRunErrorResponseSerializer,
                description="The stored file is too large to preview. Request it with download=true.",
            ),
        },
        summary="Download one version of a living artifact",
        description=(
            "Returns the content of one living artifact version. Slack file versions return their stored file, "
            "streamed from the app origin for a preview or redirected to a presigned URL with download=true. "
            "Slack canvas and message versions return their text."
        ),
        operation_id="tasks_runs_living_artifacts_version_content",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"versions/(?P<version>[0-9]+)",
        required_scopes=["task:read"],
    )
    def version_content(self, request, pk=None, version=None, **kwargs):
        task_id = self._ensure_task_accessible()
        version_number = int(str(version))
        if str(request.query_params.get("download", "")).lower() in ("1", "true"):
            download = tasks_facade.presign_task_run_living_artifact_version_download(
                self._run_id(), task_id, self.team_id, artifact_id=str(pk), version=version_number
            )
            if download.url:
                redirect = HttpResponseRedirect(download.url)
                redirect["Cache-Control"] = "no-store"
                return redirect
            if download.error == "unavailable":
                return Response(
                    TaskRunErrorResponseSerializer({"error": "Unable to read this version"}).data,
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if download.error != "not_stored":
                raise NotFound()
        content, error = tasks_facade.read_task_run_living_artifact_version(
            self._run_id(), task_id, self.team_id, artifact_id=str(pk), version=version_number
        )
        if error == "too_large":
            return Response(
                TaskRunErrorResponseSerializer(
                    {"error": "This file is too large to preview. Download it instead."}
                ).data,
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        if error == "read_failed":
            return Response(
                TaskRunErrorResponseSerializer({"error": "Unable to read this version"}).data,
                status=status.HTTP_400_BAD_REQUEST,
            )
        if content is None:
            raise NotFound()
        response = HttpResponse(content.content, content_type=content.content_type)
        response["Cache-Control"] = "no-cache"
        # Agent-written HTML or SVG must not render as a page on the app origin, so the browser always saves it.
        response["Content-Disposition"] = (
            content_disposition_header(as_attachment=True, filename=os.path.basename(content.name) or "artifact")
            or "attachment"
        )
        return response


@extend_schema(tags=["tasks"])
class LegacyDesktopAccessViewSet(viewsets.ViewSet):
    authentication_classes = [
        SessionAuthentication,
        PersonalAPIKeyAuthentication,
        OAuthAccessTokenAuthentication,
    ]
    permission_classes = [IsAuthenticated, APIScopePermission]
    scope_object = "task"
    http_method_names = ["get", "head", "options"]

    def get_permissions(self):
        return [IsAuthenticated()]

    @extend_schema(
        responses={
            200: OpenApiResponse(response=LegacyDesktopAccessResponseSerializer),
            503: OpenApiResponse(response=TaskRunErrorResponseSerializer),
        },
        summary="Check PostHog Desktop access",
        description="Compatibility endpoint for released PostHog Desktop clients.",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(detail=False, methods=["get"], url_path="check-access")
    def check_access(self, request, **kwargs):
        team = getattr(request.user, "team", None)
        if team is None:
            return Response(
                TaskRunErrorResponseSerializer(
                    {
                        "type": "service_unavailable",
                        "code": "desktop_access_unavailable",
                        "error": "We couldn't verify PostHog Desktop access. Try again.",
                    }
                ).data,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            decision = tasks_access.get_desktop_access_decision(request.user, team.organization)
        except tasks_access.DesktopAccessResolutionError:
            return Response(
                TaskRunErrorResponseSerializer(
                    {
                        "type": "service_unavailable",
                        "code": "desktop_access_unavailable",
                        "error": "We couldn't verify PostHog Desktop access. Try again.",
                    }
                ).data,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            LegacyDesktopAccessResponseSerializer(
                {
                    "has_access": decision.allowed,
                    "has_loops_access": tasks_access.has_loops_access(request.user, team),
                }
            ).data
        )


@extend_schema(tags=["sandbox-environments"])
class SandboxEnvironmentViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """API for managing sandbox environments that control network access for task runs."""

    authentication_classes = [
        SessionAuthentication,
        PersonalAPIKeyAuthentication,
        OAuthAccessTokenAuthentication,
    ]
    permission_classes = [IsAuthenticated, APIScopePermission]
    scope_object = "task"
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    lookup_value_regex = UUID_LOOKUP_REGEX

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if self.action in ("create", "partial_update", "destroy") and is_sandbox_origin_request(request):
            raise PermissionDenied("Task sandboxes cannot change sandbox environments")

    @extend_schema(responses={200: SandboxEnvironmentSerializer(many=True)})
    def list(self, request, **kwargs):
        envs = tasks_facade.list_sandbox_environments(self.team_id, request.user.id)
        page = self.paginate_queryset(envs)
        if page is not None:
            return self.get_paginated_response(SandboxEnvironmentSerializer(page, many=True).data)
        return Response(SandboxEnvironmentSerializer(envs, many=True).data)

    @extend_schema(responses={200: SandboxEnvironmentSerializer})
    def retrieve(self, request, pk=None, **kwargs):
        env = tasks_facade.get_sandbox_environment(pk, self.team_id, request.user.id)
        if env is None:
            raise NotFound()
        return Response(SandboxEnvironmentSerializer(env).data)

    @extend_schema(request=SandboxEnvironmentWriteSerializer, responses={201: SandboxEnvironmentSerializer})
    def create(self, request, **kwargs):
        serializer = SandboxEnvironmentWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            env = tasks_facade.create_sandbox_environment(self.team_id, request.user.id, **serializer.validated_data)
        except ValueError as e:
            raise ValidationError(str(e))
        return Response(SandboxEnvironmentSerializer(env).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=SandboxEnvironmentWriteSerializer, responses={200: SandboxEnvironmentSerializer})
    def partial_update(self, request, pk=None, **kwargs):
        serializer = SandboxEnvironmentWriteSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            env = tasks_facade.update_sandbox_environment(
                pk, self.team_id, request.user.id, **serializer.validated_data
            )
        except ValueError as e:
            raise ValidationError(str(e))
        if env is None:
            raise NotFound()
        return Response(SandboxEnvironmentSerializer(env).data)

    @extend_schema(responses={204: None})
    def destroy(self, request, pk=None, **kwargs):
        if not tasks_facade.delete_sandbox_environment(pk, self.team_id, request.user.id):
            raise NotFound()
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["sandbox-custom-images"])
class SandboxCustomImageViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """API for custom sandbox base images, built on top of the VM sandbox base via an image-builder agent.

    Custom images only run on the Modal VM runtime, so every action is gated on the
    `tasks-modal-vm-sandbox` flag (org-enabled with `user_created` in its origin_products payload).
    """

    authentication_classes = [
        SessionAuthentication,
        PersonalAPIKeyAuthentication,
        OAuthAccessTokenAuthentication,
    ]
    permission_classes = [IsAuthenticated, APIScopePermission]
    scope_object = "task"
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    lookup_value_regex = UUID_LOOKUP_REGEX

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method == "OPTIONS":
            return
        if not tasks_facade.sandbox_custom_images_enabled(self.team_id, request.user.id):
            raise PermissionDenied("Custom sandbox images require the Modal VM runtime, which is not enabled")

    @extend_schema(
        parameters=[SandboxCustomImageListQuerySerializer],
        responses={200: SandboxCustomImageSerializer(many=True)},
    )
    def list(self, request, **kwargs):
        query = SandboxCustomImageListQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        origin_product = query.validated_data.get("origin_product")
        origin_allowed = not origin_product or tasks_facade.sandbox_custom_images_enabled(
            self.team_id, request.user.id, origin_product=origin_product
        )
        images = tasks_facade.list_sandbox_custom_images(self.team_id, request.user.id) if origin_allowed else []
        page = self.paginate_queryset(images)
        if page is not None:
            return self.get_paginated_response(SandboxCustomImageSerializer(page, many=True).data)
        return Response(SandboxCustomImageSerializer(images, many=True).data)

    @extend_schema(responses={200: SandboxCustomImageSerializer})
    def retrieve(self, request, pk=None, **kwargs):
        image = tasks_facade.get_sandbox_custom_image(pk, self.team_id, request.user.id)
        if image is None:
            raise NotFound()
        return Response(SandboxCustomImageSerializer(image).data)

    @extend_schema(
        request=SandboxCustomImageWriteSerializer,
        responses={201: SandboxCustomImageSerializer},
        description="Create a draft custom image and start its interactive image-builder agent task. "
        "The returned builder_task_id points at the conversation.",
    )
    def create(self, request: Request, **kwargs: Any) -> Response:
        if is_sandbox_origin_request(request):
            return _sandbox_run_disabled_response()
        serializer = SandboxCustomImageWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            image = tasks_facade.create_sandbox_custom_image(
                self.team_id, cast(User, request.user).id, **serializer.validated_data
            )
        except ValueError as e:
            raise ValidationError(str(e))
        return Response(SandboxCustomImageSerializer(image).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=SandboxCustomImageUpdateSerializer,
        responses={200: SandboxCustomImageSerializer},
        description="Rename or update the description of a custom image. Only mutable metadata "
        "(name, description) is editable; the build spec and status are managed by the build flow.",
    )
    def partial_update(self, request, pk=None, **kwargs):
        serializer = SandboxCustomImageUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            image = tasks_facade.update_sandbox_custom_image(
                pk,
                self.team_id,
                request.user.id,
                **serializer.validated_data,
            )
        except ValueError as e:
            raise ValidationError(str(e))
        if image is None:
            raise NotFound()
        return Response(SandboxCustomImageSerializer(image).data)

    @extend_schema(
        request=None,
        responses={200: SandboxCustomImageSerializer},
        description="Revive (or reuse) the image's builder agent session. When the previous session has "
        "ended, a fresh one is started seeded with the stored spec — use this to update an existing image.",
    )
    @action(detail=True, methods=["post"], url_path="builder_task", required_scopes=["task:write"])
    def builder_task(self, request: Request, pk: str, **kwargs: Any) -> Response:
        if is_sandbox_origin_request(request):
            return _sandbox_run_disabled_response()
        try:
            image = tasks_facade.ensure_sandbox_custom_image_builder_task(pk, self.team_id, cast(User, request.user).id)
        except ValueError as e:
            raise ValidationError(str(e))
        if image is None:
            raise NotFound()
        return Response(SandboxCustomImageSerializer(image).data)

    @extend_schema(
        request=SandboxCustomImageBuildSerializer,
        responses={200: SandboxCustomImageSerializer},
        description="Persist the image spec (from the request body or the builder agent's sandbox), "
        "run the security scan, and on pass build and publish the image.",
    )
    @action(detail=True, methods=["post"], required_scopes=["task:write"])
    def build(self, request: Request, pk: str, **kwargs: Any) -> Response:
        if is_sandbox_origin_request(request):
            return _sandbox_run_disabled_response()
        serializer = SandboxCustomImageBuildSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            image = tasks_facade.build_sandbox_custom_image(
                pk, self.team_id, cast(User, request.user).id, spec_yaml=serializer.validated_data.get("spec_yaml")
            )
        except ValueError as e:
            raise ValidationError(str(e))
        if image is None:
            raise NotFound()
        return Response(SandboxCustomImageSerializer(image).data)

    @extend_schema(responses={204: None})
    def destroy(self, request, pk=None, **kwargs):
        if not tasks_facade.delete_sandbox_custom_image(pk, self.team_id, request.user.id):
            raise NotFound()
        return Response(status=status.HTTP_204_NO_CONTENT)
