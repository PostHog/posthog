import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Literal

from django.conf import settings
from django.db.models import Q
from django.http import HttpResponse, HttpResponseRedirect
from django.utils.timezone import now

import structlog
import posthoganalytics
from asgiref.sync import async_to_sync
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.exceptions import ErrorDetail, NotFound, PermissionDenied, ValidationError
from rest_framework.generics import get_object_or_404
from rest_framework.request import Request
from rest_framework.throttling import BaseThrottle
from temporalio.common import WorkflowIDReusePolicy

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import ImageSizeSerializer
from posthog.api.utils import action
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded, ConcurrencySlot, RateLimit
from posthog.event_usage import EventSource, get_event_source, groups
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.models.organization import Organization
from posthog.permissions import AccessControlPermission, APIScopePermission, scopes_caller_lacks
from posthog.rate_limit import (
    ExportCreateBurstRateThrottle,
    ExportCreateSustainedRateThrottle,
    ExportImageReadCreateBurstRateThrottle,
    ExportImageReadCreateProjectBurstRateThrottle,
    ExportImageReadCreateProjectSustainedRateThrottle,
    ExportImageReadCreateSustainedRateThrottle,
)
from posthog.slo.types import SloArea, SloConfig, SloOperation
from posthog.temporal.common.client import async_connect
from posthog.temporal.exports.workflows import ExportAssetWorkflow, ExportAssetWorkflowInputs

from products.access_control.backend.facade.user_access_control import AccessControlLevel
from products.access_control.backend.presentation.access_control import (
    AccessControlViewSetMixin,
    UserAccessControlSerializerMixin,
)
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Subject
from products.authorization.backend.facade.enums import Action
from products.authorization.backend.presentation.resources import resource_for_object
from products.exports.backend.asset_access import can_user_view_exported_asset, can_view_logs, is_logs_query
from products.exports.backend.facade.contracts import AssetRenderRequest
from products.exports.backend.facade.exporters import get_asset_renderer, get_export_content_path, is_product_export
from products.exports.backend.models.exported_asset import (
    MAX_AGE_CONTENT,
    ExportedAsset,
    get_content_response,
    is_valid_session_recording_id,
    read_content,
)
from products.exports.backend.source_authentication import (
    ExportTarget,
    export_target_of,
    get_export_source_authentication,
    required_scopes_for_export_target,
)
from products.exports.backend.stuck_exports import STUCK_EXPORT_MESSAGE, is_stuck_export
from products.exports.backend.tasks.image_size import CropOutsideImageError, crop_png_band
from products.exports.backend.url_security import is_heatmap_url_allowed
from products.product_analytics.backend.facade.models import Insight

# Full video exports per team per calendar month, tiered by plan.
FULL_VIDEO_EXPORTS_LIMIT_BY_TIER: dict[Literal["free", "paid", "enterprise"], int] = {
    "free": 25,
    "paid": 50,
    "enterprise": 100,
}


def get_full_video_exports_limit_for_organization(organization: Organization | None) -> int:
    """Monthly full video export limit for the organization's plan tier."""
    tier = organization.get_plan_tier() if organization is not None else "free"
    return FULL_VIDEO_EXPORTS_LIMIT_BY_TIER[tier]


logger = structlog.get_logger(__name__)

IMAGE_WIDTH_HEADER = "X-PostHog-Image-Width"
IMAGE_HEIGHT_HEADER = "X-PostHog-Image-Height"
MIN_CROP_HEIGHT = 100
MAX_CROP_HEIGHT = 5000

# An API caller waits on its export so that the response can carry the content. The wait stays
# well under the web request timeout, and each team can hold only a few waiting requests, so a
# burst of exports cannot occupy every web worker. An export past either bound keeps running and
# the caller polls the asset for the result.
BLOCKING_EXPORT_WAIT_TIMEOUT = timedelta(seconds=60)
BLOCKING_EXPORTS_PER_TEAM = 5
# The start RPC has no deadline by default, so a stalled Temporal call would hold the worker without the wait bound.
EXPORT_WORKFLOW_START_TIMEOUT = timedelta(seconds=10)

_blocking_exports_limiter = RateLimit(
    max_concurrency=BLOCKING_EXPORTS_PER_TEAM,
    limit_name="exports_blocking_per_team",
    # Stable because use() exports it as a metric label. The team goes into the Redis key instead.
    get_task_name=lambda *args, **kwargs: "exports:blocking:per-team",
    get_task_key=lambda *args, **kwargs: f"exports:blocking:per-team:{kwargs['team_id']}",
    get_task_id=lambda *args, **kwargs: kwargs["task_id"],
    # The TTL frees a slot that a dead worker did not release, so it must outlast the wait.
    ttl=int(BLOCKING_EXPORT_WAIT_TIMEOUT.total_seconds()) * 2,
    # The limit protects web workers, not ClickHouse, so the ClickHouse kill switch and the
    # per-team throttle bypass do not apply.
    apply_clickhouse_kill_switch=False,
    allow_team_bypass=False,
)


@contextmanager
def _blocking_export_slot(team_id: int, asset_id: int) -> Iterator[bool]:
    """Yield whether the request may wait on the export, and release the slot afterwards."""
    slot: ConcurrencySlot | None = None
    may_wait = True
    try:
        slot = _blocking_exports_limiter.use(team_id=team_id, task_id=str(asset_id))
    except ConcurrencyLimitExceeded:
        may_wait = False
        logger.info("export_blocking_wait_limit_reached", team_id=team_id, asset_id=asset_id)
    except Exception as e:
        # Without the limiter nothing caps the waits, so the request falls back to the async path.
        may_wait = False
        logger.warning("export_blocking_slot_unavailable", team_id=team_id, asset_id=asset_id, error=str(e))

    try:
        yield may_wait
    finally:
        if slot is not None:
            try:
                _blocking_exports_limiter.release(slot)
            except Exception as e:
                # The TTL frees the slot when this release fails.
                logger.warning("export_blocking_slot_release_failed", team_id=team_id, asset_id=asset_id, error=str(e))


class ExportedAssetSerializer(UserAccessControlSerializerMixin, serializers.ModelSerializer):
    """Standard ExportedAsset serializer that doesn't return content."""

    export_format = serializers.ChoiceField(
        choices=ExportedAsset.get_supported_format_values(),
        read_only=True,
        help_text="File format of the generated export.",
    )
    has_content = serializers.BooleanField(
        read_only=True,
        help_text="Whether the export finished and its content is ready to download. Create can return before the "
        "export finishes; poll the asset until has_content is true or exception is set.",
    )
    filename = serializers.CharField(read_only=True)

    class Meta:
        model = ExportedAsset
        fields = [
            "id",
            "dashboard",
            "insight",
            "export_format",
            "created_at",
            "has_content",
            "export_context",
            "filename",
            "expires_after",
            "exception",
            "user_access_level",
        ]
        read_only_fields = ["id", "created_at", "has_content", "filename", "expires_after", "exception"]
        extra_kwargs = {
            "expires_after": {
                "help_text": "When the export expires. Expired exports no longer appear in the API, and their content is deleted."
            },
        }

    def to_representation(self, instance):
        """Override to show stuck exports as having an exception.

        Must stay free of side effects. A stuck export reads as stuck on every serialization of the
        row, so anything emitted here — an analytics event, a write — repeats for the life of the
        asset and on every poll of the list. Terminal state is recorded once, by whichever pipeline
        fails the export.
        """
        data = super().to_representation(instance)

        if is_stuck_export(instance):
            data["exception"] = STUCK_EXPORT_MESSAGE

        return data

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        team_id = self.context.get("team_id")
        if team_id is not None:
            for name in ("dashboard", "insight"):
                field = fields[name]
                if isinstance(field, serializers.PrimaryKeyRelatedField):
                    # A Q object, because the managers rewrite a team_id keyword to the project's root team.
                    field.queryset = field.get_queryset().filter(Q(team_id=team_id))  # type: ignore[arg-type]  # DRF stubs type queryset as a Manager, which django-stubs treats as a descriptor
        return fields

    def _validate_targets_are_viewable(self, data: dict) -> None:
        user = getattr(self.context.get("request"), "user", None)
        targets = [(name, data[name]) for name in ("dashboard", "insight") if data.get(name)]
        if not isinstance(user, User) or not targets:
            return
        subject = Subject(user_id=user.pk)
        viewable = authorization.check(
            [
                CheckRequest(resource=resource_for_object(target), action=Action.VIEW, subject=subject)
                for _, target in targets
            ]
        )
        for (name, target), can_view in zip(targets, viewable):
            if not can_view:
                # The same error as a missing id, so the response does not confirm the object exists.
                message = self.fields[name].error_messages["does_not_exist"].format(pk_value=target.pk)
                raise ValidationError({name: [ErrorDetail(message, code="does_not_exist")]})

    def validate(self, data: dict) -> dict:
        if not data.get("export_format"):
            raise ValidationError("Must provide export format")

        if not data.get("dashboard") and not data.get("insight") and not data.get("export_context"):
            raise ValidationError("Either dashboard, insight or export_context is required for an export.")

        self._validate_targets_are_viewable(data)

        export_context = data.get("export_context") or {}
        self._validate_image_size(export_context, data["export_format"])
        for internal_key in ("limit_context", "execution_mode", "kind"):
            if internal_key in export_context:
                raise ValidationError({"export_context": [f"{internal_key} is not supported for exports."]})
        if export_context.get("path") and (
            str(export_context.get("method", "GET")).upper() != "GET" or export_context.get("body") is not None
        ):
            raise ValidationError(
                {"export_context": ["Exports from API endpoints only support GET requests without a request body."]}
            )
        # Truthiness, not `is not None`: an absent or empty id is a no-op everywhere downstream,
        # and rejecting it here would 400 exports that never touch a recording.
        session_recording_id = export_context.get("session_recording_id")
        if session_recording_id and not is_valid_session_recording_id(session_recording_id):
            raise ValidationError({"export_context": ["Invalid session_recording_id."]})

        # Check full video export limit for team (video session recording exports)
        export_format = data.get("export_format")

        is_full_video_export = export_format in ExportedAsset.RASTERIZED_FORMATS and export_context.get(
            "session_recording_id"
        )

        if export_format in ExportedAsset.RASTERIZED_FORMATS and get_asset_renderer(export_format) is None:
            raise ValidationError(
                {
                    "export_format": [
                        "Video export isn't available right now. Try again later, and contact support if it keeps happening."
                    ]
                }
            )

        if is_full_video_export:
            # Calculate the start of the current month
            current_time = now()
            start_of_month = current_time.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

            existing_full_video_exports_count = (
                ExportedAsset.objects.filter(
                    team_id=self.context["team_id"],
                    export_format__in=list(ExportedAsset.RASTERIZED_FORMATS),
                    export_context__session_recording_id__isnull=False,
                    created_at__gte=start_of_month,
                )
                .exclude(is_system=True)
                .count()
            )

            # Plan-tier default with an optional per-team override that acts as a floor.
            # Taking max() preserves the override's original purpose — bumping a team above
            # their tier default — without silently downgrading orgs whose tier default is
            # now higher than a legacy override set during the flat-10 era.
            get_organization = self.context.get("get_organization")
            organization = get_organization() if get_organization is not None else None
            team_limit = get_full_video_exports_limit_for_organization(organization)

            get_team = self.context.get("get_team")
            team = get_team() if get_team is not None else None
            if team is not None and team.extra_settings and "full_video_exports_limit" in team.extra_settings:
                limit_value = team.extra_settings["full_video_exports_limit"]
                try:
                    override_limit = int(limit_value)
                    if override_limit <= 0:
                        raise ValueError("Limit must be positive")
                    team_limit = max(team_limit, override_limit)
                except (ValueError, TypeError):
                    logger.warning(
                        "invalid_full_video_exports_limit",
                        team_id=team.id,
                        limit_value=limit_value,
                        limit_value_type=type(limit_value).__name__,
                    )

            if not self.context["request"].user.is_staff and existing_full_video_exports_count >= team_limit:
                raise ValidationError(
                    {
                        "export_limit_exceeded": [
                            f"Your team has reached the limit of {team_limit} full video exports this month."
                        ]
                    }
                )

        if export_context and export_context.get("heatmap_url"):
            self._validate_heatmap_url(export_context)

        data["team_id"] = self.context["team_id"]
        return data

    def _validate_image_size(self, export_context: dict, export_format: str) -> None:
        if "image_size" not in export_context:
            return
        if export_format != ExportedAsset.ExportFormat.PNG:
            raise ValidationError({"export_context": ["Image size is only supported for PNG exports."]})
        size = ImageSizeSerializer(data=export_context["image_size"])
        if not size.is_valid():
            raise ValidationError({"export_context": {"image_size": size.errors}})
        export_context["image_size"] = size.validated_data

    def _validate_heatmap_url(self, export_context: dict) -> None:
        get_team = self.context.get("get_team")
        team = get_team() if get_team is not None else Team.objects.get(pk=self.context["team_id"])
        ok, err = is_heatmap_url_allowed(export_context["heatmap_url"], export_context.get("heatmap_type"), team)
        if not ok:
            raise ValidationError({"export_context": [f"heatmap_url not allowed: {err}"]})

    def synthetic_create(self, reason: str, *args: Any, **kwargs: Any) -> ExportedAsset:
        # force_async here to avoid blocking patches to the /sharing endpoint
        return self._create_asset(self.validated_data, user=None, reason=reason, force_async=True)

    def create(self, validated_data: dict, *args: Any, **kwargs: Any) -> ExportedAsset:
        request = self.context["request"]
        source_authentication = get_export_source_authentication(request.successful_authenticator)
        if source_authentication is not None:
            validated_data.update(source_authentication)
        else:
            raise ValidationError(
                {"export_context": ["Exports from API endpoints do not support this authentication method."]}
            )
        # The view picks the scopes from the raw body, which can name a target that validation drops.
        target = ExportTarget(
            export_format=validated_data.get("export_format"),
            has_insight=validated_data.get("insight") is not None,
            has_dashboard=validated_data.get("dashboard") is not None,
            export_context=validated_data.get("export_context") or {},
        )
        if missing := scopes_caller_lacks(request, required_scopes_for_export_target(target)):
            raise PermissionDenied(f"API key missing required scope '{missing[0]}'")
        self._assert_may_export_session_recording(validated_data)
        self._assert_may_export_logs(validated_data)
        return self._create_asset(validated_data, user=request.user, reason=None)

    def _assert_may_export_logs(self, validated_data: dict) -> None:
        """Exporting a logs query must need the access that viewing logs needs."""
        user_access_control = self.user_access_control
        if user_access_control is None or not is_logs_query((validated_data.get("export_context") or {}).get("source")):
            return
        if not can_view_logs(user_access_control):
            raise PermissionDenied("You do not have access to logs.")

    def _assert_may_export_session_recording(self, validated_data: dict) -> None:
        """Rendering a recording export must need the access that viewing the recording needs."""
        session_recording_id = (validated_data.get("export_context") or {}).get("session_recording_id")
        user_access_control = self.user_access_control
        if not session_recording_id or user_access_control is None:
            return

        from posthog.session_recordings.models.session_recording import SessionRecording

        recording = SessionRecording.objects.filter(
            team_id=validated_data["team_id"], session_id=session_recording_id
        ).first()
        if recording is not None:
            allowed = user_access_control.check_access_level_for_object(recording, required_level="viewer")
        else:
            allowed = user_access_control.check_access_level_for_resource("session_recording", required_level="viewer")

        if not allowed:
            raise PermissionDenied("You do not have access to this session recording.")

    def _create_asset(
        self,
        validated_data: dict,
        user: User | None,
        reason: str | None,
        force_async: bool = False,
    ) -> ExportedAsset:
        if user is not None:
            validated_data["created_by"] = user

        instance: ExportedAsset = super().create(validated_data)

        if instance.export_format not in ExportedAsset.SUPPORTED_FORMATS:
            raise serializers.ValidationError(
                {"export_format": [f"Export format {instance.export_format} is not supported."]}
            )

        team = instance.team

        posthoganalytics.capture(
            distinct_id=user.distinct_id if user else str(team.uuid),
            event="export requested",
            properties={
                **instance.get_analytics_metadata(),
                "force_async": force_async,
                "reason": reason,
            },
            groups=groups(team.organization, team),
        )

        if not force_async:
            if instance.is_rasterized_export:
                # recordings-only
                if not (instance.export_context and instance.export_context.get("session_recording_id")):
                    raise serializers.ValidationError(
                        {"export_format": ["Video export supports session recordings only."]}
                    )

                renderer = get_asset_renderer(instance.export_format)
                # validate() rejects a rendered format with no renderer before the asset exists.
                assert renderer is not None

                logger.info("starting_rasterize_recording_workflow", asset_id=instance.id)

                try:
                    async_to_sync(renderer.start)(
                        AssetRenderRequest(
                            asset_id=instance.id,
                            team_id=team.id,
                            export_context=instance.export_context,
                            workflow_id=f"export-video-{instance.id}",
                        )
                    )
                    logger.info("rasterize_recording_workflow_dispatched", asset_id=instance.id)
                except Exception as e:
                    logger.exception("rasterize_recording_workflow_dispatch_failed", asset_id=instance.id, error=str(e))
                    raise
            else:
                self._start_export_workflow(instance, team, user, force_async=False)
        else:
            self._start_export_workflow(instance, team, user, force_async=True)

        posthoganalytics.capture(
            distinct_id=user.distinct_id if user else str(team.uuid),
            event="export created",
            properties={
                **instance.get_analytics_metadata(),
                "force_async": force_async,
                "reason": reason,
            },
            groups=groups(team.organization, team),
        )

        instance.refresh_from_db()
        insight_id = instance.insight_id
        dashboard_id = instance.dashboard_id
        if insight_id and not dashboard_id:  # logged against the insight's own activity history
            try:
                # nosemgrep: idor-lookup-without-team (insight_id validated as team-owned in validate())
                insight: Insight = Insight.objects.select_related("team__organization").get(id=insight_id)
                log_activity(
                    organization_id=insight.team.organization.id,
                    team_id=self.context["team_id"],
                    user=user,
                    was_impersonated=is_impersonated(self.context.get("request")),
                    item_id=insight_id,  # Type: ignore
                    scope="Insight",
                    activity="exported" if reason is None else f"exported for {reason}",
                    detail=Detail(
                        name=insight.name if insight.name else insight.derived_name,
                        short_id=insight.short_id,
                        changes=[
                            Change(
                                type="Insight",
                                action="exported",
                                field="export_format",
                                after=instance.export_format,
                            )
                        ],
                    ),
                )
            except Insight.DoesNotExist as ex:
                logger.warn(
                    "insight_exports.unknown_insight",
                    exception=ex,
                    insight_id=insight_id,
                )
                pass
        elif user is not None:
            # Dashboard, session recording, heatmap and SQL/HogQL query exports aren't tied to a
            # single insight's history, so they go under a dedicated ExportedAsset scope — making
            # every data export auditable. Insight-only exports are logged above (Insight scope) and
            # never reach here, so we never write two activity rows for one export. System/synthetic
            # exports (user is None, e.g. open-graph image renders) are intentionally not logged.
            self._log_exported_asset_activity(instance, user)
        return instance

    def _log_exported_asset_activity(self, instance: ExportedAsset, user: User) -> None:
        log_activity(
            organization_id=instance.team.organization_id,
            team_id=instance.team_id,
            user=user,
            was_impersonated=is_impersonated(self.context.get("request")),
            item_id=instance.id,
            scope="ExportedAsset",
            activity="exported",
            detail=Detail(
                name=self._describe_exported_asset(instance),
                type=instance.export_type,
                changes=[
                    Change(
                        type="ExportedAsset",
                        action="exported",
                        field="export_format",
                        after=instance.export_format,
                    )
                ],
            ),
        )

    @staticmethod
    def _describe_exported_asset(instance: ExportedAsset) -> str:
        """Human-readable name of what was exported, for the activity log entry."""
        context = instance.export_context or {}
        export_type = instance.export_type
        if export_type == "dashboard":
            return instance.dashboard.name if instance.dashboard and instance.dashboard.name else "a dashboard"
        if export_type == "insight":
            # Reachable only when an insight export is also tied to a dashboard (the insight-only
            # path is logged under the Insight scope above); name it after the insight either way.
            if instance.insight:
                return instance.insight.name or instance.insight.derived_name or "an insight"
            return "an insight"
        if export_type == "recording":
            session_recording_id = context.get("session_recording_id")
            return f"session recording {session_recording_id}" if session_recording_id else "a session recording"
        if export_type == "heatmap":
            heatmap_url = context.get("heatmap_url")
            return f"heatmap {heatmap_url}" if heatmap_url else "a heatmap"
        if context.get("source"):
            return "SQL query results"
        if context.get("filename"):
            return str(context["filename"])
        return "an export"

    def _run_export_workflow(
        self, instance: ExportedAsset, workflow_inputs: ExportAssetWorkflowInputs, wait: bool
    ) -> None:
        async def _run() -> None:
            client = await async_connect()
            handle = await client.start_workflow(
                ExportAssetWorkflow.run,
                workflow_inputs,
                id=f"export-asset-{instance.id}",
                task_queue=settings.ANALYTICS_PLATFORM_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.TERMINATE_IF_RUNNING,
                execution_timeout=timedelta(minutes=35),
                rpc_timeout=EXPORT_WORKFLOW_START_TIMEOUT,
            )
            if wait:
                # A timeout cancels only this wait. The workflow keeps running and stores the content on the asset.
                await asyncio.wait_for(handle.result(), timeout=BLOCKING_EXPORT_WAIT_TIMEOUT.total_seconds())

        try:
            async_to_sync(_run)()
        except TimeoutError:
            logger.info("export_workflow_wait_timed_out", asset_id=instance.id)
            return
        except Exception as e:
            # Swallow workflow failures so the API always returns a 201 with the
            # ExportedAsset record. export_asset_direct populates the exception
            # field before re-raising, so callers (frontend toast, sharing
            # endpoint) can inspect the failure on the asset itself.
            logger.info(
                "export_workflow_failed_gracefully",
                asset_id=instance.id,
                error=str(e),
            )
            return

        logger.info(
            "export_workflow_completed" if wait else "export_workflow_dispatched",
            asset_id=instance.id,
        )

    def _start_export_workflow(
        self, instance: ExportedAsset, team: Team, user: User | None, force_async: bool = False
    ) -> None:
        request = self.context.get("request")
        source = get_event_source(request) if request else EventSource.EXPORT
        distinct_id = str(user.distinct_id) if user else str(team.id)

        workflow_inputs = ExportAssetWorkflowInputs(
            exported_asset_id=instance.id,
            team_id=team.id,
            distinct_id=distinct_id,
            slo=SloConfig(
                operation=SloOperation.EXPORT,
                area=SloArea.ANALYTIC_PLATFORM,
                team_id=team.id,
                resource_id=str(instance.id),
                distinct_id=distinct_id,
                start_properties={
                    "export_format": instance.export_format,
                    "export_type": instance.export_type,
                    "source": source,
                },
                completion_properties={
                    "export_format": instance.export_format,
                    "export_type": instance.export_type,
                    "source": source,
                },
            ),
        )

        if force_async:
            self._run_export_workflow(instance, workflow_inputs, wait=False)
            return

        with _blocking_export_slot(team_id=team.id, asset_id=instance.id) as may_wait:
            self._run_export_workflow(instance, workflow_inputs, wait=may_wait)


class ExportedAssetCreateSerializer(ExportedAssetSerializer):
    export_format = serializers.ChoiceField(
        choices=[
            export_format
            for export_format in ExportedAsset.get_supported_format_values()
            if export_format != ExportedAsset.ExportFormat.JSONL
        ],
        help_text="File format to generate. Dataset JSONL exports use the dataset export endpoint.",
    )
    expires_after = serializers.DateTimeField(
        required=False,
        help_text="When the export expires, as an ISO 8601 datetime. Use it to delete a short-lived export sooner "
        "than the default. Must be in the future and no later than the default expiry for the format: 7 days for "
        "CSV and XLSX, 30 days for video, and 180 days for other formats. Rounded up to the next UTC midnight. "
        "Omit it to use the default.",
    )

    def validate(self, data: dict) -> dict:
        data = super().validate(data)
        expires_after = data.get("expires_after")
        if expires_after is not None:
            data["expires_after"] = self._validate_expires_after(expires_after, data["export_format"])
        return data

    @staticmethod
    def _validate_expires_after(expires_after: datetime, export_format: str) -> datetime:
        current_time = now()
        if expires_after <= current_time:
            raise ValidationError({"expires_after": ["expires_after must be in the future."]})
        if expires_after > current_time + ExportedAsset.get_expiry_delta(export_format):
            raise ValidationError(
                {"expires_after": ["expires_after can't be later than the default expiry for this export format."]}
            )
        return ExportedAsset.round_up_expiry(expires_after)


class ExportContentQuerySerializer(serializers.Serializer):
    download = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Set to `true` to serve the file as an attachment download.",
    )
    direct = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Set to `true` to serve a PNG export's bytes from PostHog instead of redirecting to a presigned "
        "object storage URL. Other formats ignore it.",
    )
    crop_top = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="First pixel row of a horizontal band to return from a PNG export. Must be less than the image "
        "height. Requires crop_height. The response is always the PNG bytes, and its X-PostHog-Image-Width and "
        "X-PostHog-Image-Height headers give the size of the full image.",
    )
    crop_height = serializers.IntegerField(
        required=False,
        min_value=MIN_CROP_HEIGHT,
        max_value=MAX_CROP_HEIGHT,
        help_text=f"Height in pixels of the band to return, from {MIN_CROP_HEIGHT} to {MAX_CROP_HEIGHT}. "
        "A band that runs past the bottom of the image ends at the bottom. Requires crop_top.",
    )

    def validate(self, data: dict) -> dict:
        if ("crop_top" in data) != ("crop_height" in data):
            raise ValidationError("crop_top and crop_height must be given together.")
        return data


def get_png_band_response(asset: ExportedAsset, top: int, height: int, download: bool = False) -> HttpResponse:
    if asset.export_format != ExportedAsset.ExportFormat.PNG:
        raise ValidationError({"crop_top": ["Cropping is only supported for PNG exports."]})
    try:
        band = crop_png_band(bytes(read_content(asset)), top=top, height=height)
    except CropOutsideImageError as e:
        raise ValidationError({"crop_top": [f"crop_top must be less than the image height of {e.image_height}."]})

    response = HttpResponse(band.content, content_type=ExportedAsset.ExportFormat.PNG)
    response[IMAGE_WIDTH_HEADER] = str(band.full_width)
    response[IMAGE_HEIGHT_HEADER] = str(band.full_height)
    if download:
        response["Content-Disposition"] = f'attachment; filename="{asset.filename}"'
    if not settings.DEBUG:
        response["Cache-Control"] = f"max-age={MAX_AGE_CONTENT}"
    return response


def _rendered_on_a_read_scope_by(request: Request, asset: ExportedAsset) -> bool:
    read_scope = export_target_of(asset).read_scope
    source = get_export_source_authentication(getattr(request, "successful_authenticator", None)) or {}
    return (
        read_scope is not None
        and not scopes_caller_lacks(request, [read_scope])
        and source.get("source_credential_id") is not None
        and asset.created_by_id == request.user.pk
        and asset.source_authentication == source["source_authentication"]
        and asset.source_credential_id == str(source["source_credential_id"])
    )


class ExportSourceScopePermission(APIScopePermission):
    # The source is known at object authorization; the standard request scope check still runs.
    def has_permission(self, request: Request, view: object) -> bool:
        return True

    def _get_required_scopes(self, request: Request, view: object) -> list[str]:
        return ["export:read", "logs:read"]

    def has_object_permission(self, request: Request, view: object, obj: object) -> bool:
        if not isinstance(obj, ExportedAsset):
            return True
        if scopes_caller_lacks(request, ["export:read"]):
            # A read scope reads only the images its own credential rendered. Anything else reads as
            # missing, so the response does not reveal what the asset holds.
            if not _rendered_on_a_read_scope_by(request, obj):
                raise NotFound()
            return True
        if not is_logs_query((obj.export_context or {}).get("source")):
            return True
        return super().has_permission(request, view)


class ExportCreateAccessPermission(AccessControlPermission):
    # A read scope maps to viewer access, and creating any export needs editor.
    def has_permission(self, request: Request, view: object) -> bool:
        if getattr(view, "action", None) != "create":
            return True
        return super().has_permission(request, view)

    def has_object_permission(self, request: Request, view: object, obj: object) -> bool:
        return True

    def _get_required_access_level(self, request: Request, view: object) -> AccessControlLevel:
        return "editor"


@extend_schema(extensions={"x-product": "core"})
class ExportedAssetViewSet(
    TeamAndOrgViewSetMixin,
    AccessControlViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "export"
    # Both FKs are read on every retrieve to authorize the asset, so fetch them with it.
    queryset = ExportedAsset.objects.select_related("dashboard", "insight").order_by("-created_at")
    serializer_class = ExportedAssetSerializer
    permission_classes = [ExportSourceScopePermission, ExportCreateAccessPermission]

    request_dependent_scope_actions = frozenset({"create", "retrieve", "content"})

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        if self.action in ("retrieve", "content"):
            # ExportSourceScopePermission decides which assets a target read scope can read.
            held = [
                scope
                for scope in ("export:read", "insight:read", "dashboard:read")
                if not scopes_caller_lacks(request, [scope])
            ]
            return held[:1] or ["export:read"]
        if self.action != "create":
            return None
        target = self._create_target(request)
        return required_scopes_for_export_target(target) if target is not None else ["export:write"]

    def _create_target(self, request: Request) -> ExportTarget | None:
        data: object = request.data
        if not isinstance(data, dict):
            return None
        context_field = ExportedAssetCreateSerializer(context=self.get_serializer_context()).fields["export_context"]
        export_context: object = context_field.get_value(data)
        if export_context is serializers.empty:
            export_context = {}
        else:
            export_context = context_field.run_validation(export_context)
            if export_context is None:
                export_context = {}
        export_format = data.get("export_format")
        return ExportTarget(
            export_format=export_format if isinstance(export_format, str) else None,
            has_insight=data.get("insight") not in (None, ""),
            has_dashboard=data.get("dashboard") not in (None, ""),
            export_context=export_context if isinstance(export_context, dict) else None,
        )

    def get_serializer_class(self) -> type[serializers.BaseSerializer]:
        return ExportedAssetCreateSerializer if self.action == "create" else ExportedAssetSerializer

    def get_throttles(self) -> list[BaseThrottle]:
        if self.action == "create":
            target = self._create_target(self.request)
            if target is not None and target.read_scope and scopes_caller_lacks(self.request, ["export:write"]):
                return [
                    ExportImageReadCreateBurstRateThrottle(),
                    ExportImageReadCreateSustainedRateThrottle(),
                    ExportImageReadCreateProjectBurstRateThrottle(),
                    ExportImageReadCreateProjectSustainedRateThrottle(),
                    *super().get_throttles(),
                ]
            return [ExportCreateBurstRateThrottle(), ExportCreateSustainedRateThrottle(), *super().get_throttles()]
        return super().get_throttles()

    def safely_get_queryset(self, queryset):
        """List shows only exports created by the current user."""
        if self.action == "list":
            queryset = queryset.filter(created_by=self.request.user)

            session_recording_filter = self.request.query_params.get("session_recording_id")
            if session_recording_filter:
                queryset = queryset.filter(
                    export_context__session_recording_id=session_recording_filter,
                )

            context_path_filter = self.request.query_params.get("context_path")
            if context_path_filter:
                queryset = queryset.filter(export_context__path__icontains=context_path_filter)

            # Add export format filter
            export_format_filter = self.request.query_params.get("export_format")
            if export_format_filter and export_format_filter in ExportedAsset.get_supported_format_values():
                queryset = queryset.filter(export_format=export_format_filter)

        return queryset

    def safely_get_object(self, queryset):
        instance = get_object_or_404(queryset, pk=self.kwargs["pk"])

        # The owning product authorizes these on its own endpoints, so this API only lists them and
        # redirects their content.
        if (
            is_product_export(export_format=instance.export_format, kind=instance.export_kind)
            and self.action != "content"
        ):
            raise NotFound()

        if not can_user_view_exported_asset(
            instance, user_id=self.request.user.id, user_access_control=self.user_access_control
        ):
            raise NotFound()

        return instance

    # TODO: This should be removed as it is only used by frontend exporter and can instead use the api/sharing.py endpoint
    @extend_schema(
        parameters=[ExportContentQuerySerializer],
        responses={
            200: OpenApiResponse(
                response=OpenApiTypes.BINARY,
                description="The export file, or the requested band of a PNG export. Without crop or direct, a file "
                "in object storage redirects to a presigned URL instead.",
            ),
            400: OpenApiResponse(description="The query parameters are invalid for this export."),
        },
    )
    @action(methods=["GET"], detail=True)
    def content(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        params = ExportContentQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        crop_top: int | None = params.validated_data.get("crop_top")
        crop_height: int | None = params.validated_data.get("crop_height")

        instance = self.get_object()
        if is_product_export(export_format=instance.export_format, kind=instance.export_kind):
            if crop_top is not None:
                raise ValidationError({"crop_top": ["Cropping isn't supported for this export."]})
            owner_path = get_export_content_path(
                export_format=instance.export_format,
                kind=instance.export_kind,
                team_id=instance.team_id,
                asset_id=instance.id,
                export_context=instance.export_context or {},
            )
            if owner_path is None:
                raise NotFound()
            query = request.META.get("QUERY_STRING")
            return HttpResponseRedirect(f"{owner_path}?{query}" if query else owner_path)
        download = params.validated_data.get("download") == "true"
        if crop_top is not None and crop_height is not None:
            return get_png_band_response(instance, top=crop_top, height=crop_height, download=download)
        return get_content_response(
            instance,
            download=download,
            direct=params.validated_data.get("direct") == "true",
        )
