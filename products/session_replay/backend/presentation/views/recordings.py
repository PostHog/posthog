"""The recordings API at /api/projects/:team_id/session_recordings/."""

from __future__ import annotations

import re
import json
import asyncio
import builtins
from typing import Any, cast
from urllib.parse import urlparse

from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse, JsonResponse
from django.utils import timezone

import structlog
import posthoganalytics
from clickhouse_driver.errors import ServerException
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from opentelemetry import trace
from rest_framework import exceptions, request, serializers, status, viewsets
from rest_framework.exceptions import NotFound, Throttled
from rest_framework.mixins import UpdateModelMixin
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_random_exponential

from posthog.schema import MatchingEventsResponse, ProductIntentContext, ProductKey, RecordingsQuery

from posthog.hogql.errors import ExposedHogQLError

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import ServerTimingsGathered, action
from posthog.auth import (
    ExportRendererAuthentication,
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    SessionAuthentication,
    SharingAccessTokenAuthentication,
    SharingPasswordProtectedAuthentication,
)
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.errors import ExposedCHQueryError
from posthog.event_usage import report_user_action
from posthog.exceptions import ClickHouseAtCapacity
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Detail, log_activity
from posthog.models.product_intent.product_intent import ProductIntent
from posthog.permissions import request_subject
from posthog.rate_limit import ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.session_replay.backend.facade import api as session_replay_api
from products.session_replay.backend.facade.contracts import (
    Recording,
    RecordingBlock,
    RecordingBlockFetchError,
    RecordingDeletedError,
    RegexSuggestionError,
)
from products.session_replay.backend.presentation import rate_limits
from products.session_replay.backend.presentation.rate_limits import OTEL_PLAYBACK
from products.session_replay.backend.presentation.views import recording_serializers, recording_snapshots

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)


MAX_RECORDINGS_PER_BULK_ACTION = 20


class SessionRecordingAtCapacity(Throttled):
    wait: int
    default_detail = "ClickHouse is at capacity. Try again later."

    def __init__(self, *, wait: int) -> None:
        # Passing wait to Throttled's constructor also changes the response body.
        super().__init__()
        self.wait = wait


def clean_referer_url(current_url: str | None) -> str:
    try:
        parsed_url = urlparse(current_url)
        path = str(parsed_url.path) if parsed_url.path else "unknown"

        path = re.sub(r"^/?project/\d+", "", path)

        # matches person or persons
        path = re.sub(r"^/?persons?/.*$", "person-page", path)

        path = re.sub(r"^/?insights/[^/]+/edit$", "insight-edit", path)

        path = re.sub(r"^/?insights/[^/]+$", "insight", path)

        path = re.sub(r"^/?data-management/events/[^/]+$", "data-management-events", path)
        path = re.sub(r"^/?data-management/actions/[^/]+$", "data-management-actions", path)

        path = re.sub(r"^/?replay/[a-fA-F0-9-]+$", "replay-direct", path)
        path = re.sub(r"^/?replay/playlists/.+$", "replay-playlists-direct", path)

        # remove leading and trailing slashes
        path = re.sub(r"^/+|/+$", "", path)
        path = re.sub("/", "-", path)
        return path or "unknown"
    except Exception as e:
        capture_exception(e, additional_properties={"current_url": current_url, "function_name": "clean_referer_url"})
        return "unknown"


# NOTE: Could we put the sharing stuff in the shared mixin :thinking:
class ExportRendererRecordingPermission(BasePermission):
    def has_permission(self, request: Request, view: Any) -> bool:
        authenticator = request.successful_authenticator
        if not isinstance(authenticator, ExportRendererAuthentication):
            return True

        recording_id = authenticator.export_context.get("session_recording_id")
        return (
            isinstance(recording_id, str)
            and view.action in {"retrieve", "snapshots"}
            and str(view.kwargs.get("pk")) == recording_id
        )


# The recording id is a session id. The docs keep the type and description the model's primary key gave it.
_RECORDING_ID_PARAMETER = OpenApiParameter(
    "id",
    OpenApiTypes.UUID,
    OpenApiParameter.PATH,
    description="A UUID string identifying this session recording.",
)


@extend_schema(tags=["replay"])
@extend_schema_view(
    retrieve=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
    update=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
    partial_update=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
    destroy=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
    console_logs=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
)
class SessionRecordingViewSet(
    TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.GenericViewSet, UpdateModelMixin
):
    authentication_classes = [ExportRendererAuthentication]
    permission_classes = [ExportRendererRecordingPermission]
    scope_object = "session_recording"
    scope_object_read_actions = ["list", "retrieve", "snapshots", "console_logs"]
    throttle_classes = [ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle]
    serializer_class = recording_serializers.SessionRecordingSerializer

    sharing_enabled_actions = ["retrieve", "snapshots", "snapshot_file"]

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Scope parity with the experiments API: the experiment_exposure filter reads
        # experiment data through the recordings list, so a token needs experiment:read on
        # top of the replay scope. The result replaces the default, so both are listed.
        if getattr(view, "action", None) == "list" and request.query_params.get("experiment_exposure"):
            return ["session_recording:read", "experiment:read"]
        return None

    def get_serializer_class(self) -> type[serializers.Serializer]:
        if isinstance(self.request.successful_authenticator, SharingAccessTokenAuthentication):
            return recording_serializers.SessionRecordingSharedSerializer
        else:
            return recording_serializers.SessionRecordingSerializer

    def read_object(self) -> Recording:
        recording = session_replay_api.get_recording(team=self.team, session_id=self.kwargs["pk"])
        # Share tokens and access rules trust the route's team, so a record from any other team is not found.
        if recording.team_id != self.team_id:
            raise NotFound("Recording not found")
        return recording

    def object_access_ref(self, record: Recording) -> ObjectAccessRef:
        return ObjectAccessRef(
            resource="session_recording", id=str(record.id), team_id=self.team_id, created_by_id=None
        )

    def get_throttles(self) -> builtins.list[BaseThrottle]:
        if isinstance(
            self.request.successful_authenticator,
            SharingAccessTokenAuthentication | SharingPasswordProtectedAuthentication,
        ):
            # Sharing-token requests get a per-token cap instead of per-IP / per-team.
            return [rate_limits.SharingTokenReplayThrottle()]
        if self.action == "list":
            return [
                *super().get_throttles(),
                rate_limits.ListingBurstRateThrottle(),
                rate_limits.ListingSustainedRateThrottle(),
            ]
        if self.action == "snapshots":
            return [
                *super().get_throttles(),
                rate_limits.SnapshotsBurstRateThrottle(),
                rate_limits.SnapshotsSustainedRateThrottle(),
            ]
        return super().get_throttles()

    @extend_schema(responses={200: recording_serializers.SessionRecordingListResponseSerializer(many=False)})
    def list(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        user_distinct_id = cast(User, request.user).distinct_id
        auth_type = rate_limits.request_auth_type(request)

        try:
            with tracer.start_as_current_span("list_recordings", kind=trace.SpanKind.SERVER):
                try:
                    trace.get_current_span().set_attribute("team_id", self.team_id)
                    trace.get_current_span().set_attribute("distinct_id", user_distinct_id or "unknown")
                    trace.get_current_span().set_attribute("auth_type", auth_type)
                except Exception as e:
                    # if this fails, we don't want to fail the request
                    # so we log it and continue
                    posthoganalytics.capture_exception(
                        e, distinct_id=user_distinct_id or "unknown", properties={"while": "setting tracing attributes"}
                    )

                params = request.GET.dict()
                allow_event_property_expansion = params.pop("add_events_to_property_queries", "0") == "1"
                filter_session_ids_by_date = params.pop("filter_session_ids_by_date", "0") == "1"
                with tracer.start_as_current_span("convert_filters"):
                    query = session_replay_api.recordings_query_from_params(params)

                if query.comment_text:
                    with tracer.start_as_current_span("search_comments"):
                        query.session_ids = session_replay_api.commented_session_ids(team=self.team, query=query)

                self._maybe_report_recording_list_filters_changed(request, team=self.team)
                with tracer.start_as_current_span("query_for_recordings"):
                    query_results = session_replay_api.list_recordings(
                        team=self.team,
                        user=cast(User, request.user),
                        query=query,
                        allow_event_property_expansion=allow_event_property_expansion,
                        # Explicit handoffs can include sessions outside the default date window.
                        bypass_date_window_for_session_ids=not filter_session_ids_by_date,
                        allow_combined_event_filters=True,
                    )

                with tracer.start_as_current_span("make_response"):
                    response = recording_serializers.list_recordings_response(
                        query_results,
                        context=self.get_serializer_context(),
                    )

                    return response
        except ClickHouseAtCapacity as e:
            rate_limits.count_session_recording_throttled(location="clickhouse_at_capacity", auth_type=auth_type)
            raise SessionRecordingAtCapacity(wait=e.wait) from e
        except (ExposedHogQLError, ExposedCHQueryError) as e:
            # A bad filter or query (e.g. a property referencing a field that doesn't exist on the
            # event) is the caller's problem, not a server error. Surface the actual reason as a 400
            # instead of collapsing it into a generic 500.
            raise exceptions.ValidationError(str(e), getattr(e, "code_name", None))
        except exceptions.APIException:
            # ValidationError, Throttled, and the ClickHouse capacity / timeout / memory-limit
            # exceptions already carry a correct status code and a user-safe message. Let DRF render
            # them as-is rather than masking a well-formed response behind a generic 500.
            raise
        except (ServerException, Exception) as e:
            if isinstance(e, ServerException) and "CHQueryErrorTimeoutExceeded" in str(e):
                rate_limits.count_session_recording_throttled(location="query_timeout_exceeded", auth_type=auth_type)
                raise Throttled(detail="Query timeout exceeded. Try again later.")

            posthoganalytics.capture_exception(
                e,
                distinct_id=user_distinct_id,
                properties={
                    "replay_feature": "listing_recordings",
                    "unfiltered_query": request.GET.dict(),
                    "error_should_alert": True,
                },
            )
            return Response({"error": "An internal server error occurred. Please try again later."}, status=500)

    @extend_schema(
        exclude=True,
        description="""
        Gets a list of event ids that match the given session recording filter.
        The filter must include a single session ID.
        And must include at least one event or action filter.
        This API is intended for internal use and might have unannounced breaking changes.""",
    )
    @action(methods=["GET"], detail=False)
    def matching_events(self, request: request.Request, *args: Any, **kwargs: Any) -> JsonResponse:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        query = session_replay_api.parse_recordings_query(request.GET.dict())

        if not query.session_ids or len(query.session_ids) != 1:
            raise exceptions.ValidationError(
                "Must specify exactly one session_id",
            )

        if not session_replay_api.recordings_query_has_event_filters(query):
            raise exceptions.ValidationError(
                "Must specify at least one event or action filter, or event properties filter",
            )

        matched = session_replay_api.matching_events(team=self.team, query=query)

        response = JsonResponse(data=MatchingEventsResponse(results=matched.events).model_dump())

        response.headers["Server-Timing"] = ServerTimingsGathered().to_header_string(matched.timings)
        return response

    @extend_schema(
        exclude=True,
        description="""
        Returns only viewed metadata about the recording.
        """,
    )
    @action(methods=["GET"], detail=True)
    def viewed(self, request: request.Request, *args: Any, **kwargs: Any) -> JsonResponse:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        recording: Recording = self.get_object()

        if request.user.is_anonymous:
            return JsonResponse({"viewed": False, "other_viewers": 0})

        viewers = session_replay_api.recording_viewers(
            team=self.team, user=cast(User, request.user), session_id=recording.session_id
        )
        return JsonResponse({"viewed": viewers.viewed, "other_viewers": len(viewers.other_viewers or [])})

    @extend_schema(exclude=True)
    @action(methods=["GET"], detail=True, url_path="capture_diagnostics")
    def capture_diagnostics(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Latest event properties for the recording's session, for the capture diagnostics panel."""
        recording = self.get_object()
        try:
            user = request.user if isinstance(request.user, User) else None
            properties = session_replay_api.latest_session_event_properties(
                team=self.team, user=user, session_id=recording.session_id
            )
        except Exception as e:
            # This panel is supplementary - a ClickHouse blip shouldn't 500 the whole endpoint,
            # it should just render empty like a session with no matching event would.
            capture_exception(e)
            properties = None
        # nosemgrep: api-response-must-match-schema -- this endpoint is excluded from the OpenAPI schema
        return Response({"properties": properties})

    @validated_request(
        query_serializer=recording_serializers.SessionRecordingConsoleLogsRequestSerializer,
        responses={200: recording_serializers.SessionRecordingConsoleLogsResponseSerializer},
        summary="List console logs of a session recording",
        description="Returns the browser console messages captured during a recording, oldest first.",
    )
    @action(methods=["GET"], detail=True, url_path="console_logs", pagination_class=None)
    def console_logs(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        loaded = session_replay_api.recording_with_metadata(team=self.team, recording=self.get_object())
        if loaded is None or loaded.start_time is None or loaded.end_time is None:
            raise exceptions.NotFound("Recording not found")

        params = request.validated_query_data
        page = session_replay_api.console_logs(
            team=self.team,
            user=request.user if isinstance(request.user, User) else None,
            session_id=loaded.session_id,
            recording_start=loaded.start_time,
            recording_end=loaded.end_time,
            now=timezone.now(),
            level=params.get("level"),
            after=params.get("after"),
            before=params.get("before"),
            limit=params["limit"],
            offset=params["offset"],
        )
        serializer = recording_serializers.SessionRecordingConsoleLogsResponseSerializer(
            {
                "results": page.results,
                "has_more": page.has_more,
                "console_log_capture_enabled": bool(self.team.capture_console_log_opt_in),
                "logs_expired": page.logs_expired,
            }
        )
        return Response(serializer.data)

    # Returns metadata about the recording
    def retrieve(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)

        with tracer.start_as_current_span("retrieve_recording", kind=trace.SpanKind.SERVER):
            with tracer.start_as_current_span("get_recording_object"):
                recording = session_replay_api.recording_detail(
                    team=self.team,
                    user=None if request.user.is_anonymous else cast(User, request.user),
                    recording=self.get_object(),
                )

            if recording is None:
                raise exceptions.NotFound("Recording not found")

            with tracer.start_as_current_span("serialize_recording"):
                serializer = self.get_serializer(recording)

                return Response(serializer.data)

    def update(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        recording = session_replay_api.recording_with_metadata(team=self.team, recording=self.get_object())

        if recording is None:
            raise exceptions.NotFound("Recording not found")

        serializer = recording_serializers.SessionRecordingUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        current_url = request.headers.get("Referer")
        player_metadata = serializer.validated_data.get("player_metadata", {})

        event_properties = {
            "cleaned_replay_path": clean_referer_url(current_url),
            "duration": player_metadata.get("recording_duration"),
            "recording_id": player_metadata.get("id"),
            "start_time": player_metadata.get("start_time"),
            "end_time": player_metadata.get("end_time"),
            # older recordings did not store this and so "null" is equivalent to web
            # but for reporting we want to distinguish between not loaded and no value to load
            "snapshot_source": player_metadata.get("snapshot_source", "unknown"),
            "snapshot_library": player_metadata.get("snapshot_library"),
        }
        user: User | AnonymousUser = cast(User | AnonymousUser, request.user)

        if isinstance(user, User) and not user.is_anonymous:
            if "viewed" in serializer.validated_data:
                session_replay_api.mark_recordings_viewed(
                    team=self.team, user=user, session_ids=[recording.session_id], bulk_viewed=False
                )
                report_user_action(
                    user=user,
                    event="recording viewed",
                    properties=event_properties,
                    team=self.team,
                    request=request,
                )

            if "analyzed" in serializer.validated_data:
                report_user_action(
                    user=user,
                    event="recording analyzed",
                    properties=event_properties,
                    team=self.team,
                    request=request,
                )

        return Response({"success": True})

    def destroy(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        recording = self.get_object()

        deleted_by = cast(User, request.user).email
        failed_ids = session_replay_api.delete_recordings(
            team_id=self.team.id, session_ids=[recording.session_id], deleted_by=deleted_by
        )
        if failed_ids:
            logger.warning(
                "single_delete_recording_api_failure",
                team_id=self.team.id,
                session_id=recording.session_id,
                deleted_by=deleted_by,
            )
            exc = exceptions.APIException(
                "Failed to delete recording via recording-api",
                code="recording_api_failure",
            )
            exc.status_code = 500
            raise exc

        report_user_action(
            user=cast(User, request.user),
            event="recording deleted",
            properties={"recording_id": recording.session_id},
            team=self.team,
            request=request,
        )
        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=recording.session_id,
            scope="Replay",
            activity="deleted",
            detail=Detail(name=recording.session_id),
        )
        return Response(status=204)

    @extend_schema(
        description="Delete a batch of session recordings by session ID. Deletion is permanent and cannot be undone. "
        "IDs that don't match an existing recording are skipped and counted in `total_requested` but not "
        "`deleted_count`.",
        request=recording_serializers.SessionRecordingBulkDeleteRequestSerializer,
        responses={200: recording_serializers.SessionRecordingBulkDeleteResponseSerializer},
    )
    @action(methods=["POST"], detail=False, url_path="bulk_delete")
    def bulk_delete(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Bulk delete recordings via recording-api (crypto-shredding)."""

        session_recording_ids = request.data.get("session_recording_ids", [])
        date_from = request.data.get("date_from", None)

        if not session_recording_ids or not isinstance(session_recording_ids, list):
            raise exceptions.ValidationError("session_recording_ids must be provided as a non-empty array")

        if len(session_recording_ids) > recording_serializers.MAX_RECORDINGS_PER_BULK_DELETE:
            raise exceptions.ValidationError(
                f"Cannot process more than {recording_serializers.MAX_RECORDINGS_PER_BULK_DELETE} recordings at once"
            )

        query_data = {
            "session_ids": session_recording_ids,
            "date_from": date_from,
            "date_to": None,
            "kind": "RecordingsQuery",
            # Without an explicit limit the query defaults to 50 rows, silently truncating larger batches.
            "limit": len(session_recording_ids),
        }
        query = RecordingsQuery.model_validate(query_data)
        listing_result = session_replay_api.list_recordings(
            team=self.team,
            user=None,
            query=query,
            # Each recording expires by the retention stored on it, not by the team's current setting,
            # so a window from the team's setting misses recordings kept from a longer setting.
            bypass_date_window_for_session_ids=not date_from,
        )
        # The edit check reads each recording's team while the delete acts on the request's, so they must agree.
        if any(recording.team_id != self.team.id for recording in listing_result.recordings):
            raise NotFound("Recording not found")

        subject = request_subject(request)
        editable = authorization.check(
            [
                CheckRequest(
                    resource=Resource(
                        type=ResourceType.SESSION_RECORDING, id=str(recording.id), project_id=recording.team_id
                    ),
                    action=Action.EDIT,
                    subject=subject,
                )
                for recording in listing_result.recordings
            ]
        )
        accessible_recordings = [
            recording for recording, allowed in zip(listing_result.recordings, editable, strict=True) if allowed
        ]

        session_ids = [r.session_id for r in accessible_recordings]
        deleted_by = cast(User, request.user).email
        failed_ids = (
            session_replay_api.delete_recordings(team_id=self.team.id, session_ids=session_ids, deleted_by=deleted_by)
            if session_ids
            else []
        )
        deleted_count = len(session_ids) - len(failed_ids)

        if failed_ids:
            logger.warning(
                "bulk_delete_recording_api_partial_failure",
                team_id=self.team.id,
                failed_session_ids=failed_ids,
                failed_count=len(failed_ids),
            )

        logger.info(
            "bulk_recordings_deleted",
            team_id=self.team.id,
            deleted_count=deleted_count,
            total_requested=len(session_recording_ids),
        )
        report_user_action(
            user=cast(User, request.user),
            event="recordings bulk deleted",
            properties={"deleted_count": deleted_count, "total_requested": len(session_recording_ids)},
            team=self.team,
            request=request,
        )

        if deleted_count > 0:
            log_activity(
                organization_id=cast(User, request.user).current_organization_id,
                team_id=self.team.id,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
                item_id=None,
                scope="Replay",
                activity="bulk_deleted",
                detail=Detail(
                    name=f"{deleted_count} session recordings",
                    changes=None,
                ),
            )

        success = len(failed_ids) == 0
        return Response(
            {
                "success": success,
                "deleted_count": deleted_count,
                "total_requested": len(session_recording_ids),
                "failed_ids": failed_ids,
            }
        )

    @extend_schema(exclude=True)
    @action(methods=["POST"], detail=False, url_path="bulk_viewed")
    def bulk_viewed(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Bulk mark recordings as viewed by providing a list of recording IDs."""

        session_recording_ids = request.data.get("session_recording_ids", [])

        if not session_recording_ids or not isinstance(session_recording_ids, list):
            raise exceptions.ValidationError("session_recording_ids must be provided as a non-empty array")

        if len(session_recording_ids) > MAX_RECORDINGS_PER_BULK_ACTION:
            raise exceptions.ValidationError(
                f"Cannot process more than {MAX_RECORDINGS_PER_BULK_ACTION} recordings at once"
            )

        user = cast(User, request.user)

        viewed_count = session_replay_api.mark_recordings_viewed(
            team=self.team, user=user, session_ids=session_recording_ids, bulk_viewed=True
        )

        logger.info(
            "bulk_recordings_viewed",
            team_id=self.team.id,
            user_id=user.id,
            viewed_count=viewed_count,
            total_requested=len(session_recording_ids),
        )

        return Response({"success": True, "viewed_count": viewed_count, "total_requested": len(session_recording_ids)})

    @extend_schema(exclude=True)
    @action(methods=["POST"], detail=False, url_path="bulk_not_viewed")
    def bulk_not_viewed(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Bulk mark recordings as not viewed by providing a list of recording IDs."""

        session_recording_ids = request.data.get("session_recording_ids", [])

        if not session_recording_ids or not isinstance(session_recording_ids, list):
            raise exceptions.ValidationError("session_recording_ids must be provided as a non-empty array")

        if len(session_recording_ids) > MAX_RECORDINGS_PER_BULK_ACTION:
            raise exceptions.ValidationError(
                f"Cannot process more than {MAX_RECORDINGS_PER_BULK_ACTION} recordings at once"
            )

        user = cast(User, request.user)

        deleted_count = session_replay_api.unmark_recordings_viewed(
            team=self.team, user=user, session_ids=session_recording_ids
        )

        logger.info(
            "bulk_recordings_not_viewed",
            team_id=self.team.id,
            user_id=user.id,
            not_viewed_count=deleted_count,
            total_requested=len(session_recording_ids),
        )

        return Response(
            {"success": True, "not_viewed_count": deleted_count, "total_requested": len(session_recording_ids)}
        )

    @extend_schema(exclude=True)
    @action(methods=["POST"], detail=False, url_path="batch_check_exists")
    def batch_check_exists(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Batch check which session IDs have recordings.

        Returns a dict mapping session_id -> exists (boolean).
        Only positive results (exists=True) are cached.
        Negative results are not cached since recordings may still be ingesting.
        """
        session_ids = request.data.get("session_ids", [])

        if not session_ids or not isinstance(session_ids, list):
            raise exceptions.ValidationError("session_ids must be provided as a non-empty array")

        if len(session_ids) > 100:
            raise exceptions.ValidationError("Cannot check more than 100 session IDs at once")

        if not all(isinstance(sid, str) for sid in session_ids):
            raise exceptions.ValidationError("session_ids must contain only strings")

        results = session_replay_api.batch_session_exists(self.team, session_ids)
        return Response({"results": results})

    @tracer.start_as_current_span("replay_snapshots_api")
    @extend_schema(exclude=True)
    @action(
        methods=["GET"],
        detail=True,
        renderer_classes=[recording_snapshots.SurrogatePairSafeJSONRenderer],
    )
    def snapshots(self, request: request.Request, **kwargs: Any) -> HttpResponse:
        """
        Clients need to call this API twice.
        First without a source parameter to get a list of sources supported by the given session.
        And then once for each source in the returned list to get the actual snapshots.
        """

        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        timer = ServerTimingsGathered()

        with timer("get_recording"):
            recording: Recording = self.get_object()

        trace.get_current_span().set_attribute("team_id", self.team_id)
        trace.get_current_span().set_attribute("session_id", str(recording.session_id))

        auth_type = rate_limits.request_auth_type(request)
        is_personal_api_key = auth_type == "personal_api_key"
        serializer = recording_snapshots.SessionRecordingSnapshotsRequestSerializer(
            data=request.GET.dict(),
            context={
                "max_blob_keys": recording_snapshots.max_snapshot_blob_keys(request),
                "if_none_match": request.headers.get("If-None-Match"),
            },
        )
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data

        source = validated_data.get("source")
        source_log_label = source or "listing"

        decompress: bool = validated_data.get("decompress", True)

        if not session_replay_api.recording_exists(team=self.team, session_id=recording.session_id):
            raise exceptions.NotFound("Recording not found")

        recording_snapshots.SNAPSHOT_SOURCE_REQUESTED.labels(
            source=source_log_label, is_personal_api_key=str(is_personal_api_key).lower(), auth_type=auth_type
        ).inc()

        if is_personal_api_key:
            personal_api_authenticator = cast(PersonalAPIKeyAuthentication, request.successful_authenticator)
            used_key = personal_api_authenticator.personal_api_key
            recording_snapshots.SNAPSHOTS_BY_PERSONAL_API_KEY_COUNTER.labels(
                key_label=used_key.label, source=source_log_label
            ).inc()
            # we want to track personal api key usage of this endpoint
            # with better visibility than just the token in a counter
            posthoganalytics.capture(
                distinct_id=self._distinct_id_from_request(request),
                event="snapshots_api_called_with_personal_api_key",
                properties={
                    "key_label": used_key.label,
                    "key_scopes": used_key.scopes,
                    "key_scoped_teams": used_key.scoped_teams,
                    "session_requested": recording.session_id,
                    "recording_start_time": recording.start_time,
                    "source": source_log_label,
                },
            )

        try:
            response: Response | HttpResponse
            if source == "blob_v2" and "min_blob_key" in validated_data:
                # The tier limits cover only personal API keys, so cap browser sessions and OAuth agents here. Exports and
                # ID-JAG tokens also resolve to a real user, but they must not share that user's quota.
                if isinstance(request.successful_authenticator, SessionAuthentication | OAuthAccessTokenAuthentication):
                    for throttle in (
                        rate_limits.SnapshotsUserBurstRateThrottle(),
                        rate_limits.SnapshotsUserSustainedRateThrottle(),
                    ):
                        if not throttle.allow_request(request, self):
                            raise Throttled(wait=throttle.wait())
                response = self._stream_blob_v2_to_client(
                    recording,
                    timer,
                    min_blob_key=validated_data["min_blob_key"],
                    max_blob_key=validated_data["max_blob_key"],
                    decompress=decompress,
                )
            else:
                response = self._gather_session_recording_sources(recording, timer, auth_type=auth_type)

            response.headers["Server-Timing"] = timer.to_header_string()
            return response
        except (NotFound, Throttled):
            raise
        except RecordingDeletedError as e:
            logger.info(
                "recording_permanently_deleted",
                session_id=str(recording.session_id),
                team_id=self.team.id,
                deleted_at=e.deleted_at,
                deleted_by=e.deleted_by,
            )
            return Response(
                {
                    "error": "recording_deleted",
                    "message": "This recording has been permanently deleted",
                    "deleted_at": e.deleted_at,
                    "deleted_by": e.deleted_by,
                },
                status=status.HTTP_410_GONE,
            )
        except Exception as e:
            posthoganalytics.capture_exception(
                e,
                distinct_id=self._distinct_id_from_request(request),
                properties={
                    "location": "session_recording_api.snapshots",
                    "session_id": str(recording.session_id) if recording else None,
                    "$exception_fingerprint": f"session_recording_api.snapshots.{e.__class__.__name__}",
                },
            )
            is_ch_error = isinstance(e, ClickHouseAtCapacity)

            message = (
                "ClickHouse over capacity. Please retry"
                if is_ch_error
                else "An unexpected error has occurred. Please try again later."
            )

            response_status = (
                status.HTTP_503_SERVICE_UNAVAILABLE if is_ch_error else status.HTTP_500_INTERNAL_SERVER_ERROR
            )

            response = Response({"error": message}, status=response_status)
            if isinstance(e, ClickHouseAtCapacity):
                response["Retry-After"] = str(e.wait)
            return response

    def _maybe_report_recording_list_filters_changed(self, request: request.Request, team: Team) -> None:
        """
        If the applied filters were modified by the user, capture only the partial filters
        applied (not the full filters object, since that's harder to search through in event props).
        Take each key from the filter and change it to `partial_filter_chosen_{key}`
        """
        user_modified_filters = request.GET.get("user_modified_filters")
        if user_modified_filters:
            user_modified_filters_obj = json.loads(user_modified_filters)
            partial_filters = {
                f"partial_filter_chosen_{key}": value for key, value in user_modified_filters_obj.items()
            }
            current_url = request.headers.get("Referer")
            session_id = request.headers.get("X-POSTHOG-SESSION-ID")

            report_user_action(
                user=cast(User, request.user),
                event="recording list filters changed",
                properties=partial_filters,
                team=team,
                request=request,
            )

            ProductIntent.register(
                team=team,
                product_type=ProductKey.SESSION_REPLAY,
                context=ProductIntentContext.SESSION_REPLAY_SET_FILTERS,
                user=cast(User, request.user),
                metadata={"$current_url": current_url, "$session_id": session_id, **partial_filters},
            )

    @retry(
        retry=retry_if_exception_type(ClickHouseAtCapacity),
        # if retrying doesn't work, raise the actual error, not a retry error
        reraise=True,
        # try again after 0.2 seconds
        # and then exponentially waits up to a max of 3 seconds between requests
        wait=wait_random_exponential(multiplier=0.2, max=3),
        # make a maximum of 6 attempts before stopping
        stop=stop_after_attempt(6),
    )
    def _gather_session_recording_sources(
        self,
        recording: Recording,
        timer: ServerTimingsGathered,
        auth_type: str = "unknown",
    ) -> Response:
        sources: list[dict] = []

        with OTEL_PLAYBACK.timed_histogram_twin(
            recording_snapshots.GATHER_RECORDING_SOURCES_HISTOGRAM, {"blob_version": "v2"}
        ):
            with timer("list_blocks__gather_session_recording_sources"):
                # Uncached, so a recording deleted a moment ago fails here before the player asks for any block.
                blocks = session_replay_api.list_recording_blocks_uncached(
                    team_id=self.team_id, session_id=recording.session_id
                )

            # Only encrypted recordings get refs, so a recording from before encryption has no urls.
            access = (
                recording_snapshots.replay_blocks_access_for_player(
                    self.request, self.team_id, str(recording.session_id)
                )
                if any(block.ref for block in blocks)
                else None
            )

            for i, block in enumerate(blocks):
                source = {
                    "source": "blob_v2",
                    "start_timestamp": block.start_timestamp,
                    "end_timestamp": block.end_timestamp,
                    "blob_key": str(i),
                }
                if access and block.ref:
                    # Relative, so the URL never takes its host from the request and the player keeps it same-origin.
                    source["url"] = access.path_prefix + block.ref
                sources.append(source)

            with timer("serialize_data__gather_session_recording_sources"):
                serializer = recording_snapshots.SessionRecordingSourcesSerializer(
                    {
                        "sources": sorted(sources, key=lambda x: x.get("start_timestamp", -1)),
                        "replay_proxy_token": recording_snapshots.replay_proxy_token_for_player(
                            self.request, self.team_id
                        ),
                        "block_token": access.token.token if access else None,
                        "block_token_expires_at": access.token.expires_at if access else None,
                    }
                )

            return Response(serializer.data)

    @staticmethod
    def _distinct_id_from_request(request: Request):
        try:
            if isinstance(request.user, User):
                return str(request.user.distinct_id)
            elif isinstance(request.successful_authenticator, PersonalAPIKeyAuthentication):
                return cast(
                    PersonalAPIKeyAuthentication, request.successful_authenticator
                ).personal_api_key.user.distinct_id
            elif isinstance(request.user, AnonymousUser):
                return "shared" if request.GET.get("sharing_access_token", None) else "anonymous"
            else:
                # Service credentials authenticate as synthetic users, which the request's user type leaves out.
                return "anonymous"  # type: ignore[unreachable]
        except:
            return "unknown"

    async def _fetch_and_validate_blocks(
        self,
        recording: Recording,
        timer: ServerTimingsGathered,
        min_blob_key: int,
        max_blob_key: int,
    ) -> builtins.list[RecordingBlock]:
        with (
            timer("list_blocks__stream_blob_v2_to_client"),
            tracer.start_as_current_span("list_blocks__stream_blob_v2_to_client"),
        ):
            blocks = await session_replay_api.list_recording_blocks(self.team_id, recording.session_id)
            if not blocks:
                raise exceptions.NotFound("Session recording not found")

        if max_blob_key >= len(blocks):
            raise exceptions.NotFound("Block index out of range")

        return blocks

    async def _fetch_blocks(
        self,
        blocks: builtins.list[RecordingBlock],
        min_blob_key: int,
        max_blob_key: int,
        recording: Recording,
        timer: ServerTimingsGathered,
        decompress: bool,
    ) -> builtins.list[bytes]:
        compress_label = "decompressed" if decompress else "compressed"
        span_name = f"fetch_{compress_label}_blocks"

        with OTEL_PLAYBACK.timed_histogram_twin(
            recording_snapshots.FETCH_BLOCKS_HISTOGRAM, {"decompress": str(decompress)}
        ):
            with timer(span_name), tracer.start_as_current_span(span_name):
                try:
                    return await session_replay_api.fetch_recording_blocks(
                        team_id=self.team.id,
                        session_id=recording.session_id,
                        blocks=blocks,
                        min_blob_key=min_blob_key,
                        max_blob_key=max_blob_key,
                        decompress=decompress,
                    )
                except RecordingBlockFetchError:
                    raise exceptions.APIException("Failed to load recording block")

    @tracer.start_as_current_span("_stream_blob_v2_to_client")
    def _stream_blob_v2_to_client(
        self,
        recording: Recording,
        timer: ServerTimingsGathered,
        min_blob_key: int,
        max_blob_key: int,
        decompress: bool = True,
    ) -> HttpResponse:
        async def _run() -> HttpResponse:
            with OTEL_PLAYBACK.timed_histogram_twin(
                recording_snapshots.STREAM_RESPONSE_TO_CLIENT_HISTOGRAM,
                {"blob_version": "v2", "decompress": str(decompress)},
            ):
                blocks = await self._fetch_and_validate_blocks(recording, timer, min_blob_key, max_blob_key)

                blocks_data = await self._fetch_blocks(
                    blocks, min_blob_key, max_blob_key, recording, timer, decompress=decompress
                )

                if decompress:
                    response = HttpResponse(
                        content=b"".join(blocks_data).rstrip(b"\n"),
                        content_type="application/jsonl",
                    )
                else:
                    response = HttpResponse(
                        content=recording_snapshots.length_prefix_blocks(blocks_data),
                        content_type="application/octet-stream",
                    )

                response["Cache-Control"] = "max-age=3600"
                response["Content-Disposition"] = "inline"
                return response

        return asyncio.run(_run())

    @extend_schema(
        exclude=True,
        description="Generate regex patterns using AI. This is in development and likely to change, you should not depend on this API.",
    )
    @action(methods=["POST"], detail=False, url_path="ai/regex")
    def ai_regex(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        if not request.user.is_authenticated:
            raise exceptions.NotAuthenticated()

        if "regex" not in request.data:
            raise exceptions.ValidationError("Missing required field: regex")

        try:
            response_data = session_replay_api.suggest_regex(
                team_id=self.team.id,
                distinct_id=self._distinct_id_from_request(request),
                description=request.data["regex"],
            )
        except RegexSuggestionError as e:
            raise exceptions.ValidationError(str(e))

        return Response(response_data)
