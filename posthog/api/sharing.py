import json
from collections.abc import Callable, Mapping
from copy import copy
from typing import Any, Optional, cast
from urllib.parse import urlparse, urlunparse

from django.core.exceptions import ImproperlyConfigured
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Model, Q
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.templatetags.static import static
from django.utils.functional import SimpleLazyObject
from django.utils.timezone import now
from django.views.decorators.clickjacking import xframe_options_exempt

import jwt
import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from pydantic import BaseModel
from rest_framework import mixins, response, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import SAFE_METHODS
from rest_framework.request import Request

from posthog.schema import SharingConfigurationSettings

from posthog.api.data_color_theme import DataColorTheme, PublicDataColorThemeSerializer
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.services.query import process_query_dict
from posthog.api.shared import TeamPublicSerializer
from posthog.api.sharing_publish_gate import denied_resources_in_share, insights_hidden_in_share
from posthog.auth import (
    SharingAccessTokenAuthentication,
    SharingPasswordProtectedAuthentication,
    mint_export_renderer_token,
)
from posthog.clickhouse.client.async_task_chain import task_chain_context
from posthog.constants import AvailableFeature
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.hogql_queries.query_runner import ExecutionMode, shared_insights_execution_mode
from posthog.hogql_queries.refresh_policy import ComputeSurface
from posthog.ip_restrictions import ip_restrictions_exempt
from posthog.models import SharePassword, SharingConfiguration, Team
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.models.resource_transfer.visitors.insight import InsightVisitor
from posthog.models.user import User
from posthog.rate_limit import (
    BurstRateThrottle,
    SharePasswordThrottle,
    SharePasswordVolumeThrottle,
    SustainedRateThrottle,
)
from posthog.scopes.catalog import APIScopeObject
from posthog.shared_link_user import SharedLinkUser
from posthog.user_permissions import UserPermissions
from posthog.utils import get_ip_address, get_persisted_feature_flags_for_app_context, render_template
from posthog.views import preflight_check

from products.access_control.backend.facade.api import team_has_public_sharing_access_rules
from products.access_control.backend.facade.user_access_control import (
    AccessControlLevel,
    UserAccessControl,
    access_level_satisfied_for_resource,
)
from products.access_control.backend.presentation.access_control import (
    AccessControlViewSetMixin,
    UserAccessControlSerializerMixin,
)
from products.authorization.backend.facade.contracts import Subject
from products.cohorts.backend.models.cohort import Cohort
from products.dashboards.backend.facade.access import dashboard_access_method, record_dashboard_view
from products.dashboards.backend.facade.api import get_dashboard
from products.dashboards.backend.facade.contracts import DashboardSummary
from products.dashboards.backend.presentation.views.dashboard import DashboardSerializer
from products.exports.backend.api.exports import ExportedAssetCreateSerializer
from products.exports.backend.facade.api import export_limit_context, query_with_reference_lines
from products.exports.backend.models.exported_asset import (
    EXPORTED_ASSET_PURPOSE_RENDER,
    EXPORTED_ASSET_PURPOSE_SUBSCRIPTION_DELIVERY,
    ExportedAsset,
    asset_for_token,
    get_content_response,
)
from products.exports.backend.url_security import is_heatmap_url_allowed
from products.notebooks.backend.facade.content import extract_inline_query_nodes, filter_notebook_content_for_sharing
from products.notebooks.backend.models import Notebook
from products.notebooks.backend.presentation.views.notebook import NotebookSerializer
from products.product_analytics.backend.facade.api import (
    insight_variables_for_team,
    lock_insight_for_evaluation,
    record_insight_view,
)
from products.product_analytics.backend.facade.models import Insight
from products.product_analytics.backend.presentation.insight import InsightSerializer
from products.session_replay.backend.facade import api as session_replay_api

logger = structlog.get_logger(__name__)


def shared_url_as_png(url: str = "") -> str:
    validated_url = urlparse(url)
    path = validated_url.path

    extension = ".png"
    if not path.endswith(extension):
        path = f"{path}{extension}"

    new_url = validated_url._replace(path=path)
    return urlunparse(new_url)


def _log_share_password_attempt(
    resource: SharingConfiguration, request: Request, success: bool, validated_password: Optional[SharePassword] = None
) -> None:
    """Log password validation attempts for sharing configurations"""
    client_ip = get_ip_address(request) or "unknown"

    if resource.dashboard:
        scope = "Dashboard"
        item_id = str(resource.dashboard.id)
        resource_type = "dashboard"
        resource_name = resource.dashboard.name
    elif resource.insight:
        scope = "Insight"
        item_id = str(resource.insight.id)
        resource_type = "insight"
        resource_name = resource.insight.name
    elif resource.notebook:
        scope = "Notebook"
        item_id = str(resource.notebook.short_id)
        resource_type = "notebook"
        resource_name = resource.notebook.title or "Untitled"
    else:
        return

    base_params = {
        "organization_id": resource.team.organization.id,
        "team_id": resource.team.id,
        "user": None,
        "was_impersonated": False,
        "item_id": item_id,
        "scope": scope,
    }

    change_data = {
        "access_token_suffix": resource.access_token[-6:] if resource.access_token else None,
        "client_ip": client_ip,
        "success": success,
        "resource_type": resource_type,
    }

    if success and validated_password:
        change_data["password_id"] = str(validated_password.id)
        change_data["password_note"] = validated_password.note or "Untitled password"
        activity_name = "share_login_success"
        detail_name = resource_name
    else:
        activity_name = "share_login_failed"
        detail_name = resource_name

    log_activity(
        **base_params,
        activity=activity_name,
        detail=Detail(
            name=detail_name,
            changes=[
                Change(
                    type=scope,  # Use the same scope as the activity log (Dashboard/Insight/Replay)
                    action="changed",
                    field="authentication_attempt",
                    after=change_data,
                )
            ],
        ),
    )


# A check raises PermissionDenied when the requesting user doesn't hold ``required_level`` on the target.
SharingResourceAccessCheck = Callable[
    ["SharingConfigurationViewSet", UserAccessControl, SharingConfiguration, AccessControlLevel], None
]


def _denied_message(resource_label: str, required_level: AccessControlLevel) -> str:
    if required_level == "editor":
        return f"You don't have edit permissions for this {resource_label}."
    return f"You don't have access to this {resource_label}."


def _require_resource_access(
    field_name: str, resource: APIScopeObject, resource_label: str
) -> SharingResourceAccessCheck:
    def check(
        _view: "SharingConfigurationViewSet",
        user_access_control: UserAccessControl,
        sharing: SharingConfiguration,
        required_level: AccessControlLevel,
    ) -> None:
        target = cast(Model, getattr(sharing, field_name))
        access_level = user_access_control.get_user_access_level(target)
        if not access_level or not access_level_satisfied_for_resource(resource, access_level, required_level):
            raise PermissionDenied(_denied_message(resource_label, required_level))

    return check


def _require_recording_access(
    _view: "SharingConfigurationViewSet",
    user_access_control: UserAccessControl,
    sharing: SharingConfiguration,
    required_level: AccessControlLevel,
) -> None:
    # A recording may have no row before it is shared, so session replay decides by its session id.
    if not session_replay_api.recording_access_satisfied(
        sharing.team_id,
        str(sharing.recording_id),
        Subject(user_id=cast(User, user_access_control.user).pk),
        "editor" if required_level == "editor" else "viewer",
    ):
        raise PermissionDenied(_denied_message("recording", required_level))


# Maps every shareable FK on SharingConfiguration to the permission check that gates access to it.
# A ``None`` value means the resource is created server-side and is not reachable through this viewset; if such
# a config ever reaches the gate we fail closed rather than fall through to "allowed". The relationship is
# enforced against the model below, so a newly added shareable resource cannot ship without a decision here.
SHARING_RESOURCE_ACCESS_CHECKS: dict[str, SharingResourceAccessCheck | None] = {
    "dashboard": _require_resource_access("dashboard", "dashboard", "dashboard"),
    "insight": _require_resource_access("insight", "insight", "insight"),
    "recording": _require_recording_access,
    "notebook": _require_resource_access("notebook", "notebook", "notebook"),
    # The user interviews product is retired. No flow creates these configs, and this viewset never edits them.
    "interviewee_context": None,
}


def _assert_every_shareable_resource_is_gated() -> None:
    model_fields = SharingConfiguration.shareable_resource_fields()
    registered = set(SHARING_RESOURCE_ACCESS_CHECKS)
    missing = model_fields - registered
    unexpected = registered - model_fields
    if missing or unexpected:
        raise ImproperlyConfigured(
            "SHARING_RESOURCE_ACCESS_CHECKS is out of sync with SharingConfiguration's shareable FK fields. "
            f"Missing a sharing access check for: {sorted(missing)}. "
            f"Access check registered for a non-existent field: {sorted(unexpected)}. "
            "Every shareable resource needs an explicit permission check (or None when it is not "
            "reachable through SharingConfigurationViewSet)."
        )


_assert_every_shareable_resource_is_gated()


# NOTE: We can't use a standard permission system as we are using Detail view on a non-detail route
def check_can_access_sharing_configuration(
    view: "SharingConfigurationViewSet", request: Request, sharing: SharingConfiguration
) -> bool:
    """A share token grants anonymous access to the resource, so reading one needs at least the access
    the token hands out, and changing one needs edit access."""
    required_level: AccessControlLevel = "viewer" if request.method in SAFE_METHODS else "editor"

    # Check if organization allows publicly shared resources
    if (
        required_level == "editor"
        and request.data.get("enabled")
        and sharing.team.organization.is_feature_available(AvailableFeature.ORGANIZATION_SECURITY_SETTINGS)
        and not sharing.team.organization.allow_publicly_shared_resources
    ):
        raise PermissionDenied("Public sharing is disabled for this organization.")

    user_access_control = UserAccessControl(cast(User, request.user), team=view.team)

    for field_name, access_check in SHARING_RESOURCE_ACCESS_CHECKS.items():
        if getattr(sharing, f"{field_name}_id") is None:
            continue
        if access_check is None:
            raise PermissionDenied("This resource cannot be shared through this endpoint.")
        access_check(view, user_access_control, sharing, required_level)

    return True


def export_asset_for_opengraph(resource: SharingConfiguration) -> ExportedAsset | None:
    serializer = ExportedAssetCreateSerializer(
        data={
            "insight": resource.insight.pk if resource.insight else None,
            "dashboard": resource.dashboard.pk if resource.dashboard else None,
            "export_format": "image/png",
            "export_context": {"sharing_configuration_id": resource.pk},
        },
        context={"team_id": cast(Team, resource.team).pk},
    )
    serializer.is_valid(raise_exception=True)
    export_asset = serializer.synthetic_create("opengraph image")
    return export_asset


def get_themes_for_team(team: Team):
    global_and_team_themes = DataColorTheme.objects.filter(Q(team_id=team.pk) | Q(team_id=None))
    # The shared payload is served to anonymous viewers, so use the serializer without `created_by`.
    themes = PublicDataColorThemeSerializer(global_and_team_themes, many=True).data
    return themes


def get_global_themes():
    global_themes = DataColorTheme.objects.filter(Q(team_id=None))
    themes = PublicDataColorThemeSerializer(global_themes, many=True).data
    return themes


def build_shared_app_context(team: Team, request: Request) -> dict[str, Any]:
    """
    Build app context for shared dashboards/insights similar to what render_template creates.
    This provides the same structure as window.POSTHOG_APP_CONTEXT.
    """
    from django.conf import settings

    from posthog.utils import get_git_commit_short

    return {
        "current_user": None,
        "current_project": None,
        "current_team": TeamPublicSerializer(team, context={"request": request}, many=False).data,
        "preflight": json.loads(preflight_check(request).getvalue()),
        "default_event_name": "$pageview",
        "switched_team": None,
        "suggested_users_with_access": None,
        "commit_sha": get_git_commit_short(),
        "livestream_host": settings.LIVESTREAM_HOST,
        "persisted_feature_flags": get_persisted_feature_flags_for_app_context(),
        "anonymous": True,
    }


class SharePasswordSerializer(serializers.ModelSerializer):
    created_by_email = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField())
    def get_created_by_email(self, obj):
        return obj.created_by.email if obj.created_by else "deleted user"

    class Meta:
        model = SharePassword
        fields = ["id", "created_at", "note", "created_by_email", "is_active"]
        read_only_fields = ["id", "created_at", "created_by_email", "is_active"]


class SharePasswordCreateSerializer(serializers.Serializer):
    raw_password = serializers.CharField(
        required=False, allow_blank=True, help_text="If not provided, a random password will be generated"
    )
    note = serializers.CharField(required=False, allow_blank=True, max_length=100)

    def validate_raw_password(self, value):
        if value and len(value) < 8:
            raise serializers.ValidationError("Password must be at least 8 characters long.")
        return value


class SharingConfigurationSerializer(UserAccessControlSerializerMixin, serializers.ModelSerializer):
    settings = serializers.JSONField(required=False, allow_null=True)
    share_passwords = serializers.SerializerMethodField()
    has_relevant_access_controls = serializers.SerializerMethodField(
        help_text="Whether the project has configured access controls for shared content or its underlying data."
    )

    class Meta:
        model = SharingConfiguration
        fields = [
            "created_at",
            "enabled",
            "access_token",
            "settings",
            "password_required",
            "share_passwords",
            "user_access_level",
            "has_relevant_access_controls",
        ]
        read_only_fields = ["created_at", "access_token", "share_passwords", "user_access_level"]

    @extend_schema_field(serializers.BooleanField())
    def get_has_relevant_access_controls(self, obj: SharingConfiguration) -> bool:
        if not (obj.dashboard_id or obj.notebook_id or obj.insight_id):
            return False
        if not obj.team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
            return False
        return team_has_public_sharing_access_rules(team_id=obj.team_id)

    def validate_settings(self, value: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if value is None:
            return None
        try:
            # Filter out unknown fields before validation since the schema has extra="forbid"
            known_fields = SharingConfigurationSettings.model_fields.keys()
            filtered_data = {k: v for k, v in value.items() if k in known_fields}

            validated_settings = SharingConfigurationSettings.model_validate(filtered_data, strict=False)
            result = validated_settings.model_dump(exclude_none=True)
            return result
        except Exception as e:
            capture_exception(e)
            raise serializers.ValidationError("Invalid settings format")

    @extend_schema_field(SharePasswordSerializer(many=True))
    def get_share_passwords(self, obj):
        # Return empty list for unsaved instances to avoid database relationship access
        if not obj.pk:
            return []
        return SharePasswordSerializer(obj.share_passwords.filter(is_active=True), many=True).data


def _widens_share(validated_data: Mapping[str, Any], config: SharingConfiguration | None) -> bool:
    """Whether the update shows the share to more people: it enables the share, or it removes the
    password of a live share. With no `config`, whether it can, whatever the share's state.
    It reads the serializer's validated values, because the serializer also accepts spellings
    such as "0" or "off" for false."""
    enables = validated_data.get("enabled") is True and (config is None or not config.enabled)
    removes_password = validated_data.get("password_required") is False and (
        config is None or (config.enabled and config.password_required)
    )
    return enables or removes_password


def _publish_access_error(user: User, team: Team, config: SharingConfiguration) -> str | None:
    """Why the user may not enable this share, or None when they may. The link serves the shared
    queries and every insight a shared dashboard or notebook shows, so the publisher must be able
    to run and view all of them. Insights come first, because a table error could name a table
    that only an insight the user can't view reads."""
    if hidden_insights := insights_hidden_in_share(user, team, config):
        shared_kind = "dashboard" if config.dashboard_id else "notebook"
        hidden_names = ", ".join(f"`{name}`" for name in hidden_insights)
        return (
            f"Can't enable sharing: you don't have access to the insights {hidden_names}, "
            f"which this {shared_kind} shows. Ask an admin for access, or remove those insights first."
        )
    if denied_resources := denied_resources_in_share(user, team, config):
        denied_names = ", ".join(f"`{name}`" for name in denied_resources)
        return (
            f"Can't enable sharing: you don't have access to {denied_names}, "
            "which the shared queries use. Ask an admin for access, or remove those queries first."
        )
    return None


@extend_schema(extensions={"x-product": "core"})
class SharingConfigurationViewSet(
    TeamAndOrgViewSetMixin, AccessControlViewSetMixin, mixins.ListModelMixin, viewsets.GenericViewSet
):
    scope_object = "sharing_configuration"
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "destroy",
        "refresh",
        "create_password",
        "delete_password",
    ]
    pagination_class = None
    queryset = SharingConfiguration.objects.select_related("dashboard", "insight", "notebook")
    serializer_class = SharingConfigurationSerializer

    def get_serializer_context(
        self,
    ) -> dict[str, Any]:
        context = super().get_serializer_context()

        dashboard_id = context.get("dashboard_id")
        insight_id = context.get("insight_id")
        recording_id = context.get("recording_id")
        notebook_short_id = context.get("notebook_id")

        if not dashboard_id and not insight_id and not recording_id and not notebook_short_id:
            raise ValidationError("Either a dashboard, insight, recording or notebook must be specified")

        if dashboard_id:
            dashboard = get_dashboard(team_id=self.team.id, dashboard_id=dashboard_id)
            if dashboard is None:
                raise NotFound("Dashboard not found.")
            context["dashboard"] = dashboard
        if insight_id:
            try:
                context["insight"] = Insight.objects.get(id=insight_id, team__project_id=self.team.project_id)
            except Insight.DoesNotExist:
                raise NotFound("Insight not found.")
        if recording_id:
            # A recording may have no row until it is shared; ensure_recording creates it at the write paths.
            context["recording_session_id"] = str(recording_id)
        if notebook_short_id:
            try:
                context["notebook"] = Notebook.objects.get(short_id=notebook_short_id, team=self.team)
            except Notebook.DoesNotExist:
                raise NotFound("Notebook not found.")

        # Deferred: every insight and dashboard response carries this, but only payloads that
        # hold variables read it, so resolving it eagerly costs a query on every list request.
        context["insight_variables"] = SimpleLazyObject(lambda: insight_variables_for_team(self.team.pk))

        return context

    def _get_sharing_configuration(self, context: dict[str, Any], dedupe: bool = False):
        """
        Gets but does not create a SharingConfiguration. Only once enabled do we actually store it.

        ``dedupe`` expires duplicate active rows, which is a mutation — only pass it from a write
        path that has already authorized the caller via ``check_can_access_sharing_configuration``.
        The read path (``list``) must leave it ``False`` so that merely viewing the sharing config
        never invalidates public share tokens.
        """
        context = context or self.get_serializer_context()
        dashboard_summary: DashboardSummary | None = context.get("dashboard")
        dashboard_id = dashboard_summary.id if dashboard_summary else None
        insight = context.get("insight")
        recording_session_id = context.get("recording_session_id")
        notebook = context.get("notebook")

        config_kwargs = {
            "team_id": self.team_id,
            "insight": insight,
            "dashboard_id": dashboard_id,
            "recording_id": recording_session_id,
            "notebook": notebook,
            "expires_at": None,
        }

        instance = SharingConfiguration.get_active_for_resource(
            dedupe=dedupe,
            team_id=self.team_id,
            insight=insight,
            dashboard_id=dashboard_id,
            recording_id=recording_session_id,
            notebook=notebook,
        )
        if instance is None:
            instance = SharingConfiguration(**config_kwargs)

        dashboard = instance.dashboard if dashboard_id else None
        if dashboard is not None:
            # Ensure the legacy dashboard fields are in sync with the sharing configuration
            if dashboard.share_token and dashboard.share_token != instance.access_token:
                if (
                    SharingConfiguration.objects.filter(access_token=dashboard.share_token)
                    .exclude(pk=instance.pk)
                    .exists()
                ):
                    if instance.pk:
                        dashboard.share_token = instance.access_token
                        dashboard.is_shared = instance.enabled
                    else:
                        dashboard.share_token = None
                        dashboard.is_shared = False
                    dashboard.save(update_fields=["share_token", "is_shared"])
                else:
                    # The legacy token isn't owned by any config, so adopt it onto this one. Only
                    # migrate the token, never ``enabled``: this helper runs on the read path
                    # (``list``), and ``dashboard.is_shared`` is a deprecated field holding stale
                    # legacy data, so enabling off it would let a plain GET silently make a
                    # dashboard public. Sharing is only ever turned on through an explicit PATCH.
                    instance.access_token = dashboard.share_token
                    instance.save()

        return instance

    def list(self, request: Request, *args: Any, **kwargs: Any) -> response.Response:
        context = self.get_serializer_context()
        instance = self._get_sharing_configuration(context)

        # The parent resource is resolved from the URL, so DRF never runs object permissions here.
        check_can_access_sharing_configuration(self, request, instance)

        serializer = self.get_serializer(instance, context)
        serializer.is_valid(raise_exception=True)

        return response.Response(serializer.data)

    def patch(self, request: Request, *args: Any, **kwargs: Any) -> response.Response:
        context = self.get_serializer_context()
        instance = self._get_sharing_configuration(context)

        check_can_access_sharing_configuration(self, request, instance)

        if request.data.get("password_required", False):
            if not self.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
                return response.Response(
                    {"error": "Sharing with password requires the Access Control feature"}, status=403
                )

        # Publishing is the access decision for shared links (queries on the public page execute
        # without warehouse access control), so gate every update that widens the audience: the
        # publisher must have access to everything the artifact queries and shows, or sharing
        # becomes an escalation channel.
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        gate_widening = (
            _widens_share(serializer.validated_data, None)
            and self.team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL)
            and not self.user_access_control.is_organization_admin
        )

        with transaction.atomic():
            if context.get("recording_session_id"):
                session_replay_api.ensure_recording(self.team_id, context["recording_session_id"])

            instance.lock_resource()
            instance = self._get_sharing_configuration(context, dedupe=True)
            widens = gate_widening and _widens_share(serializer.validated_data, instance)
            if widens:
                # An insight save holds this lock while it checks whether its dashboards are shared, so
                # the queries read below are the queries the link serves once this request commits.
                for insight_id in sorted(instance.get_connected_insight_ids()):
                    lock_insight_for_evaluation(team_id=self.team_id, insight_id=insight_id)
            # Checked under the resource lock: a tile transfer holds the same lock while it checks the share state.
            publish_error = _publish_access_error(cast(User, request.user), self.team, instance) if widens else None
            if publish_error:
                raise ValidationError(publish_error)
            serializer.instance = instance
            was_enabled = instance.enabled
            serializer.save(**({"shared_by": request.user} if serializer.validated_data.get("enabled") else {}))

            if serializer.validated_data.get("enabled") is False:
                SharingConfiguration.objects.filter(
                    team_id=self.team_id,
                    dashboard_id=instance.dashboard_id,
                    insight_id=instance.insight_id,
                    notebook_id=instance.notebook_id,
                    recording_id=instance.recording_id,
                ).update(enabled=False)

        if context.get("insight") and "enabled" in serializer.validated_data:
            name = instance.insight.name or instance.insight.derived_name
            log_activity(
                organization_id=None,
                team_id=self.team_id,
                user=cast(User, self.request.user),
                was_impersonated=is_impersonated(self.request),
                item_id=instance.insight.pk,
                scope="Insight",
                activity="sharing " + ("enabled" if serializer.data.get("enabled") else "disabled"),
                detail=Detail(
                    name=str(name) if name else None,
                    changes=[
                        Change(
                            type="Insight",
                            action="changed",
                            field="sharing",
                            before=was_enabled,
                            after=serializer.data.get("enabled"),
                        )
                    ],
                    short_id=str(instance.insight.short_id),
                ),
            )

        if context.get("dashboard") and "enabled" in request.data:
            log_activity(
                organization_id=None,
                team_id=self.team_id,
                user=cast(User, self.request.user),
                was_impersonated=is_impersonated(self.request),
                item_id=instance.dashboard.pk,
                scope="Dashboard",
                activity="sharing " + ("enabled" if serializer.data.get("enabled") else "disabled"),
                detail=Detail(
                    name=instance.dashboard.name,
                    changes=[
                        Change(
                            type="Dashboard",
                            action="changed",
                            field="sharing",
                            before=was_enabled,
                            after=serializer.data.get("enabled"),
                        )
                    ],
                ),
            )

        if context.get("notebook") and "enabled" in serializer.validated_data:
            log_activity(
                organization_id=None,
                team_id=self.team_id,
                user=cast(User, self.request.user),
                was_impersonated=is_impersonated(self.request),
                item_id=instance.notebook.short_id,
                scope="Notebook",
                activity="sharing " + ("enabled" if serializer.data.get("enabled") else "disabled"),
                detail=Detail(
                    name=instance.notebook.title or None,
                    changes=[
                        Change(
                            type="Notebook",
                            action="changed",
                            field="sharing",
                            before=was_enabled,
                            after=serializer.data.get("enabled"),
                        )
                    ],
                    short_id=str(instance.notebook.short_id),
                ),
            )

        # Open-graph image rendering is only wired up for dashboards/insights today.
        if not context.get("recording_session_id") and not context.get("notebook") and serializer.data.get("enabled"):
            export_asset_for_opengraph(instance)

        return response.Response(serializer.data)

    @action(methods=["POST"], detail=False)
    def refresh(self, request: Request, *args: Any, **kwargs: Any) -> response.Response:
        context = self.get_serializer_context()
        instance = self._get_sharing_configuration(context)

        check_can_access_sharing_configuration(self, request, instance)

        if context.get("recording_session_id"):
            # Only after the access check: rotating the token locks the recording's row, which may not exist yet.
            session_replay_api.ensure_recording(self.team_id, context["recording_session_id"])

        # Create new sharing configuration and expire the old one
        new_instance = instance.rotate_access_token()

        if context.get("insight"):
            name = new_instance.insight.name or new_instance.insight.derived_name
            log_activity(
                organization_id=None,
                team_id=self.team_id,
                user=cast(User, self.request.user),
                was_impersonated=is_impersonated(self.request),
                item_id=new_instance.insight.pk,
                scope="Insight",
                activity="access token refreshed",
                detail=Detail(
                    name=str(name) if name else None,
                    short_id=str(new_instance.insight.short_id),
                ),
            )

        if context.get("dashboard"):
            log_activity(
                organization_id=None,
                team_id=self.team_id,
                user=cast(User, self.request.user),
                was_impersonated=is_impersonated(self.request),
                item_id=new_instance.dashboard.pk,
                scope="Dashboard",
                activity="access token refreshed",
                detail=Detail(name=new_instance.dashboard.name),
            )

        if context.get("notebook"):
            log_activity(
                organization_id=None,
                team_id=self.team_id,
                user=cast(User, self.request.user),
                was_impersonated=is_impersonated(self.request),
                item_id=new_instance.notebook.short_id,
                scope="Notebook",
                activity="access token refreshed",
                detail=Detail(
                    name=new_instance.notebook.title or None,
                    short_id=str(new_instance.notebook.short_id),
                ),
            )

        serializer = self.get_serializer(new_instance)
        return response.Response(serializer.data)

    @action(detail=False, methods=["post"], url_path="passwords")
    def create_password(self, request: Request, *args: Any, **kwargs: Any) -> response.Response:
        """Create a new password for the sharing configuration."""
        context = self.get_serializer_context()
        sharing_config = self._get_sharing_configuration(context)

        check_can_access_sharing_configuration(self, request, sharing_config)

        sharing_config = self._get_sharing_configuration(context, dedupe=True)

        if not sharing_config.password_required:
            return response.Response(
                {"error": "Password protection must be enabled before creating passwords"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not self.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
            return response.Response(
                {"error": "Password management requires the Access Control feature"},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Save the sharing config if it's new
        if not sharing_config.id:
            sharing_config.save()

        serializer = SharePasswordCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        share_password, raw_password = SharePassword.create_password(
            sharing_configuration=sharing_config,
            created_by=cast(User, request.user),
            raw_password=serializer.validated_data.get("raw_password") or None,
            note=serializer.validated_data.get("note", ""),
        )

        return response.Response(
            {
                "id": share_password.id,
                "password": raw_password,  # Only returned once on creation
                "note": share_password.note,
                "created_at": share_password.created_at,
                "created_by_email": share_password.created_by.email if share_password.created_by else "deleted user",
            },
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(parameters=[OpenApiParameter("password_id", OpenApiTypes.STR, OpenApiParameter.PATH)])
    @action(detail=False, methods=["delete"], url_path="passwords/(?P<password_id>[^/.]+)")
    def delete_password(self, request: Request, password_id: str, *args: Any, **kwargs: Any) -> response.Response:
        """Delete a password from the sharing configuration."""
        context = self.get_serializer_context()
        sharing_config = self._get_sharing_configuration(context)

        check_can_access_sharing_configuration(self, request, sharing_config)

        sharing_config = self._get_sharing_configuration(context, dedupe=True)

        if not self.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
            return response.Response(
                {"error": "Password management requires the Access Control feature"},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            share_password = sharing_config.share_passwords.get(id=password_id, is_active=True)
            share_password.is_active = False
            share_password.save()
            return response.Response(status=status.HTTP_204_NO_CONTENT)
        except SharePassword.DoesNotExist:
            raise NotFound("Password not found")


def custom_404_response(request):
    """Returns a custom 404 page."""
    return render(request, "shared_resource_404.html", status=404)


def _compute_inline_query_results_for_shared_notebook(
    notebook: Notebook, team: Team, user: Optional[User]
) -> dict[str, Any]:
    """Pre-compute results for every inline (non-saved-insight) ``ph-query`` node in a notebook.

    Mirrors the shared-insight path (`InsightSerializer.insight_result`) but for queries that
    live inline in node attrs rather than as a `SavedInsightNode`. Each query is executed under
    `shared_insights_execution_mode`, which uses the cache aggressively and refreshes async if
    stale — the same throttle dashboards use. Queries run as the shared-link user (anonymous).

    Returns a map of ``nodeId -> serialized result dict``. Nodes whose query fails to execute
    are silently omitted; the frontend renders ``UnsupportedNodePlaceholder`` for any inline
    node it doesn't have a cached result for.
    """
    results_by_node_id: dict[str, Any] = {}
    inline_nodes = extract_inline_query_nodes(notebook.content)
    if not inline_nodes:
        return results_by_node_id

    # cache_age_seconds is deliberately unused: blocking-if-stale passes through the whitelist
    # without a throttle override, so there is nothing to thread into process_query_dict here.
    execution_mode = shared_insights_execution_mode(
        ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
    ).execution_mode
    for node_id, query in inline_nodes:
        serialized: dict | None = None
        try:
            result = process_query_dict(
                team,
                query,
                execution_mode=execution_mode,
                user=user,
            )
            if isinstance(result, BaseModel):
                serialized = result.model_dump(mode="json")
            elif isinstance(result, dict):
                serialized = result
        except Exception as e:
            # One bad node must not break the whole shared notebook — the frontend will fall
            # back to UnsupportedNodePlaceholder for any node missing from this map.
            logger.warning(
                "shared_notebook_inline_query_failed",
                notebook_short_id=notebook.short_id,
                node_id=node_id,
                exc_info=True,
            )
            capture_exception(e)
            continue

        if serialized is None:
            continue  # type: ignore

        # `process_query_dict` swallows pydantic validation errors and returns a `QueryResponse`
        # with `error` populated. Don't ship those to anonymous viewers — the placeholder is a
        # better surface than a serialized validation traceback.
        if serialized.get("error"):
            logger.warning(
                "shared_notebook_inline_query_returned_error",
                notebook_short_id=notebook.short_id,
                node_id=node_id,
                error=serialized.get("error"),
            )
            continue
        results_by_node_id[node_id] = serialized
    return results_by_node_id


def _collect_cohorts_for_sharing(insights: list[Insight], team: Team) -> list[dict[str, Any]]:
    # Shared viewers can't hit /api/cohorts/, so inline id+name for any referenced cohort.
    cohort_ids: set[int] = set()
    for insight in insights:
        cohort_ids.update(InsightVisitor._extract_cohort_ids(insight.filters, insight.query))

    if not cohort_ids:
        return []

    return list(
        Cohort.objects.filter(id__in=cohort_ids, team__project_id=team.project_id, deleted=False).values("id", "name")
    )


class SharingViewerPageViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    NOTE: This ViewSet takes care of multiple rendering cases:
    1. Shared Resources like Shared Dashboard or Insight
    2. Embedded Resources (same as sharing but with slightly modified UI)
    3. Export Rendering - used by the worker to load a webpage for taking an image screenshot of
    4. Export downloading - used to download the actual content of an export if requested with the correct extension
    """

    # Only use sharing-specific authentication, ignore regular PostHog auth
    authentication_classes = [SharingPasswordProtectedAuthentication, SharingAccessTokenAuthentication]
    permission_classes = []
    # SharePasswordThrottle is deliberately not here - it's charged manually in retrieve(),
    # only on a wrong password, so a correct one always succeeds regardless of its budget.
    throttle_classes = [BurstRateThrottle, SustainedRateThrottle, SharePasswordVolumeThrottle]
    serializer_class = SharingConfigurationSerializer  # Required by DRF but not used in practice

    # Set by get_object() when the resolved resource is an ExportedAsset whose token carried a purpose claim.
    _token_purpose: str | None = None

    def initial(self, request, *args, **kwargs):
        """Override to ensure we don't apply any session authentication."""
        # Save and clear any existing user to ensure we start fresh
        self._original_user = getattr(request, "user", None)

        # Set user to AnonymousUser before calling super() to ensure throttle checks work
        from django.contrib.auth.models import AnonymousUser

        request.user = AnonymousUser()

        super().initial(request, *args, **kwargs)

        # If no sharing auth succeeded, ensure user remains anonymous
        if not request.user:
            request.user = AnonymousUser()

    def get_object(self) -> Optional[SharingConfiguration | ExportedAsset]:
        # JWT based access (ExportedAsset)
        token = self.request.query_params.get("token")
        if token:
            try:
                asset, self._token_purpose = asset_for_token(token)
                if asset:
                    return asset
            except (ExportedAsset.DoesNotExist, jwt.InvalidTokenError):
                raise NotFound()

        # Path based access (SharingConfiguration only)
        access_token = self.kwargs.get("access_token", "").split(".")[0]
        if access_token:
            try:
                sharing_configuration = (
                    SharingConfiguration.objects.select_related(
                        "dashboard",
                        "insight",
                        "notebook",
                    )
                    .filter(
                        Q(expires_at__isnull=True) | Q(expires_at__gt=now()),
                        SharingConfiguration.without_retired_resources_q(),
                    )
                    .get(access_token=access_token)
                )
            except SharingConfiguration.DoesNotExist:
                raise NotFound()

            if sharing_configuration and sharing_configuration.enabled:
                # Additional validation: if user is JWT authenticated, ensure the JWT is for this specific share
                if isinstance(self.request.successful_authenticator, SharingPasswordProtectedAuthentication):
                    jwt_sharing_config = self.request.successful_authenticator.sharing_configuration
                    if jwt_sharing_config.access_token != access_token:
                        # JWT is valid but for a different share - clear authentication to show unlock page
                        self.request._not_authenticated()

                return sharing_configuration

        return None

    def _validate_share_password(
        self, sharing_configuration: SharingConfiguration, raw_password: str
    ) -> Optional[SharePassword]:
        """
        Validate password against SharePassword entries.
        Returns the matching SharePassword if found, None otherwise.
        """
        for share_password in sharing_configuration.share_passwords.filter(is_active=True):
            if share_password.check_password(raw_password):
                return share_password

        return None

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Any:
        return self.retrieve(request, *args, **kwargs)

    def _is_blocked_by_exported_asset_token_surface(
        self, resource: SharingConfiguration | ExportedAsset, request: Request, token_purpose: str | None
    ) -> bool:
        if not isinstance(resource, ExportedAsset):
            return False

        if token_purpose == EXPORTED_ASSET_PURPOSE_RENDER:
            return request.path != "/exporter"
        if token_purpose == EXPORTED_ASSET_PURPOSE_SUBSCRIPTION_DELIVERY:
            return not request.path.endswith(f".{resource.file_ext}")
        return False

    def _is_blocked_by_public_sharing_setting(
        self, resource: SharingConfiguration | ExportedAsset, request: Request, token_purpose: str | None
    ) -> bool:
        organization = resource.team.organization
        if not organization.is_feature_available(AvailableFeature.ORGANIZATION_SECURITY_SETTINGS):
            return False
        if organization.allow_publicly_shared_resources:
            return False

        if token_purpose in (
            EXPORTED_ASSET_PURPOSE_RENDER,
            EXPORTED_ASSET_PURPOSE_SUBSCRIPTION_DELIVERY,
        ):
            return False

        return True

    @xframe_options_exempt
    @ip_restrictions_exempt
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Any:
        try:
            resource = self.get_object()
        except NotFound:
            resource = None

        if not resource:
            return custom_404_response(self.request)

        if self._is_blocked_by_exported_asset_token_surface(resource, request, self._token_purpose):
            return custom_404_response(self.request)

        if self._is_blocked_by_public_sharing_setting(resource, request, self._token_purpose):
            return custom_404_response(self.request)

        embedded = "embedded" in request.GET or "/embedded/" in request.path

        # Parse cache_keys parameter if present (used by image exporter to guarantee cache hits).
        # Only the export worker's own render page may name a cache key: it warms the entry itself and
        # reaches this view with a render-purpose asset token. On /shared/, /embedded/ and
        # /shared_dashboard/ the caller is an anonymous viewer, so the parameter is ignored.
        export_cache_keys: Optional[dict[int, str]] = None
        is_export_render = isinstance(resource, ExportedAsset) and self._token_purpose == EXPORTED_ASSET_PURPOSE_RENDER
        if is_export_render and (cache_keys_param := request.GET.get("cache_keys")):
            try:
                raw_cache_keys = json.loads(cache_keys_param)
                export_cache_keys = {int(k): v for k, v in raw_cache_keys.items()}
            except (json.JSONDecodeError, ValueError, TypeError):
                logger.warning(
                    "export_cache_keys_parse_error",
                    cache_keys_param=cache_keys_param,
                    message="Failed to parse cache_keys parameter - continuing without it",
                )

        # The /shared/ page resolves the token from the URL, so no authenticator runs and request.user
        # is a bare AnonymousUser. Shared queries execute without warehouse access control.
        shared_link_user = (
            cast("User | None", SharedLinkUser(resource)) if isinstance(resource, SharingConfiguration) else None
        )

        context: dict[str, Any] = {
            "view": self,
            "request": request,
            "user_permissions": UserPermissions(cast(User, request.user), resource.team),
            "is_shared": True,
            "get_team": lambda: resource.team,
            "insight_variables": SimpleLazyObject(lambda: insight_variables_for_team(resource.team.pk)),
            "export_cache_keys": export_cache_keys,
            "shared_link_user": shared_link_user,
            # exported_data is embedded into the page with stdlib json.dumps, which cannot
            # serialize raw cached result bytes (orjson.Fragment)
            "require_parsed_results": True,
            "dashboard_access_method": dashboard_access_method(request, is_shared=True, is_embedded=embedded),
            "compute_surface": ComputeSurface.SHARED,
        }
        exported_data: dict[str, Any] = {"type": "embed" if embedded else "scene"}

        if "whitelabel" in request.GET and resource.team.organization.is_feature_available(
            AvailableFeature.WHITE_LABELLING
        ):
            exported_data.update({"whitelabel": True})

        if isinstance(resource, SharingConfiguration) and resource.password_required:
            # Check if user is already authenticated via JWT token (Bearer or cookie)
            is_jwt_authenticated = isinstance(request.successful_authenticator, SharingPasswordProtectedAuthentication)

            # Anything that isn't a password submission needs the unlock page unless it already
            # carries a valid share token - DRF routes HEAD through the same action as GET
            if request.method != "POST" and not is_jwt_authenticated:
                exported_data["type"] = "unlock"

                settings_data = getattr(resource, "settings", {}) or {}
                if settings_data.get("whitelabel") and resource.team.organization.is_feature_available(
                    AvailableFeature.WHITE_LABELLING
                ):
                    exported_data["whitelabel"] = True
                if settings_data.get("theme") in {"light", "dark", "system"}:
                    exported_data["theme"] = settings_data["theme"]

                # Don't include app_context in the initial unlock page for security
                # It will be provided after authentication
                return render_template(
                    "exporter.html",
                    request=request,
                    context={
                        "exported_data": json.dumps(exported_data, cls=DjangoJSONEncoder),
                        "add_safe_og_tags": resource.insight or resource.dashboard,
                        "add_og_tags": None,
                    },
                )
            elif request.method != "POST":
                # JWT authenticated (via cookie or Bearer) - render full app context

                # Include the JWT token from the cookie so frontend can use it for API calls
                jwt_token = request.COOKIES.get("posthog_sharing_token")
                if jwt_token:
                    exported_data["shareToken"] = jwt_token
                # Continue processing to add dashboard/insight data to exported_data
            elif request.method == "POST":
                validated_password = None
                if "password" in request.data:
                    validated_password = self._validate_share_password(resource, request.data["password"])

                if not validated_password:
                    # Charged only on a wrong guess, so a correct password always succeeds even
                    # if an attacker has driven this link's wrong-guess budget to its cap -
                    # SharePasswordVolumeThrottle bounds the total POST rate this depends on.
                    wrong_password_throttle = SharePasswordThrottle()
                    if not wrong_password_throttle.allow_request(request, self):
                        # Logged only below the cap, not here: logging every throttled guess too would
                        # write activity-log rows at SharePasswordVolumeThrottle's rate instead of this one's.
                        throttle_response = response.Response(
                            {"error": "Too many attempts on this link. Wait a minute and try again."}, status=429
                        )
                        throttle_response["Retry-After"] = str(int(wrong_password_throttle.wait()))
                        return throttle_response

                    _log_share_password_attempt(resource, request, success=False)
                    return response.Response({"error": "Incorrect password"}, status=401)

                _log_share_password_attempt(resource, request, success=True, validated_password=validated_password)

                # Password is correct - generate JWT token, set cookie, and return token
                jwt_token = resource.generate_password_protected_token(validated_password)
                response_data = response.Response({"shareToken": jwt_token})
                # Set HTTP-only cookie that expires with the JWT (24 hours)
                # Scope the cookie to this specific share path to avoid conflicts between shares
                # Extract the base path without any file extensions (e.g., "/shared/token.png" -> "/shared/token")
                cookie_path = request.path.split(".")[0]
                response_data.set_cookie(
                    "posthog_sharing_token",
                    jwt_token,
                    max_age=24 * 60 * 60,  # 24 hours in seconds
                    path=cookie_path,
                    httponly=True,
                    secure=request.is_secure(),
                    samesite="Lax",
                )
                return response_data

        if isinstance(resource, SharingConfiguration) and request.path.endswith(f".png"):
            exported_data["accessToken"] = resource.access_token
            exported_asset = self.exported_asset_for_sharing_configuration(resource)
            if not exported_asset:
                raise NotFound()
            try:
                return get_content_response(exported_asset, False)
            except NotFound:
                fallback = HttpResponseRedirect(static("blank-dashboard-hog.png"))
                fallback["Cache-Control"] = "no-store"
                return fallback
        elif isinstance(resource, SharingConfiguration):
            exported_data["accessToken"] = resource.access_token
        elif isinstance(resource, ExportedAsset):
            if request.path.endswith(f".{resource.file_ext}"):
                return get_content_response(resource, request.query_params.get("download") == "true")
            exported_data["type"] = "image"

        add_safe_og_tags = resource.insight or resource.dashboard
        add_og_tags = add_safe_og_tags and not (
            isinstance(resource, SharingConfiguration) and resource.password_required
        )
        asset_description = ""

        # Check both query params (legacy) and settings for configuration options
        state = getattr(resource, "settings", {}) or {}

        if resource.insight and not resource.insight.deleted:
            # Both insight AND dashboard can be set. If both it is assumed we should render that
            context["dashboard"] = resource.dashboard
            asset_title = resource.insight.name or resource.insight.derived_name
            asset_description = resource.insight.description or ""
            record_insight_view(insight_id=resource.insight.pk)

            # Add hideExtraDetails to context so that PII related information is not returned to the client
            insight_context = {**context, "hide_extra_details": state.get("hideExtraDetails", False)}
            insight_data = InsightSerializer(resource.insight, many=False, context=insight_context).data
            if (
                is_export_render
                and isinstance(resource, ExportedAsset)
                and resource.export_context
                and resource.export_context.get("reference_lines")
            ):
                insight_data["query"] = query_with_reference_lines(
                    insight_data.get("query") or {}, resource.export_context["reference_lines"]
                )
            exported_data.update({"insight": insight_data})
            exported_data.update({"themes": get_themes_for_team(resource.team)})
            exported_data.update({"cohorts": _collect_cohorts_for_sharing([resource.insight], resource.team)})
        elif resource.dashboard and not resource.dashboard.deleted:
            asset_title = resource.dashboard.name
            asset_description = resource.dashboard.description or ""
            record_dashboard_view(dashboard_id=resource.dashboard.id, access_method=context["dashboard_access_method"])
            # Reload the stamp that the view just wrote, so the payload shows this view as the last access.
            resource.dashboard.refresh_from_db(fields=["last_accessed_at"])

            with task_chain_context():
                # Viewers of a shared dashboard never get the tile details panel, so the people
                # who created and last modified the dashboard and its tiles stay out of the payload
                dashboard_context = {**context, "hide_extra_details": True}
                dashboard = resource.dashboard
                if is_export_render and isinstance(resource, ExportedAsset):
                    dashboard = copy(dashboard)
                    dashboard.filters = resource.get_dashboard_filters()
                dashboard_data = DashboardSerializer(dashboard, context=dashboard_context).data
                # We don't want the dashboard to be accidentally loaded via the shared endpoint
                exported_data.update({"dashboard": dashboard_data})
            exported_data.update({"themes": get_themes_for_team(resource.team)})
            dashboard_insights = [
                tile.insight
                for tile in resource.dashboard.tiles.select_related("insight").filter(insight__deleted=False)
                if tile.insight is not None
            ]
            exported_data.update({"cohorts": _collect_cohorts_for_sharing(dashboard_insights, resource.team)})
        elif (
            isinstance(resource, ExportedAsset)
            and resource.export_context
            and resource.export_context.get("session_recording_id")
        ):
            # Handle replay export via export_context
            session_recording_id = resource.export_context.get("session_recording_id")
            timestamp = resource.export_context.get("timestamp")

            if not session_recording_id:
                raise NotFound("Invalid replay export - missing session_recording_id")

            # Validate session_recording_id format (UUID-like)
            if not isinstance(session_recording_id, str) or len(session_recording_id) > 200:
                raise NotFound("Invalid session_recording_id format")

            # Validate timestamp is a number if present
            if timestamp is not None:
                try:
                    timestamp = float(timestamp)
                    if timestamp < 0:  # Negative timestamps don't make sense
                        timestamp = 0
                except (ValueError, TypeError):
                    timestamp = 0  # Default to start if invalid

            try:
                # Create a scoped JWT for the recording
                export_access_token = ""
                if resource.created_by and resource.created_by.id:
                    export_access_token = mint_export_renderer_token(
                        user_id=resource.created_by.id,
                        team_id=resource.team_id,
                        exported_asset_id=resource.id,
                        scope="session_recording:read",
                    )

                asset_title = "Session Recording"
                asset_description = f"Recording {session_recording_id}"

                mode = resource.export_context.get("mode")
                if mode not in ("screenshot", "video"):
                    mode = "screenshot"

                recording_data = session_replay_api.shared_recording_data(
                    resource.team_id, session_recording_id, serializer_context=context, create_missing=True
                )

                exported_data.update(
                    {
                        "type": "replay_export",
                        "recording": recording_data,
                        "timestamp": timestamp,
                        "session_recording_id": session_recording_id,
                        "exportToken": export_access_token,
                        "noBorder": True,
                        "autoplay": True,
                        "mode": mode,
                    }
                )

            except Exception:
                raise NotFound("No recording found")
        elif (
            isinstance(resource, ExportedAsset)
            and resource.export_context
            and resource.export_context.get("heatmap_url")
        ):
            # Handle heatmap export via export_context
            heatmap_url = resource.export_context.get("heatmap_url")

            if not heatmap_url:
                raise NotFound("Invalid heatmap export - missing heatmap_url")

            ok, err = is_heatmap_url_allowed(heatmap_url, resource.export_context.get("heatmap_type"), resource.team)
            if not ok:
                raise ValidationError(f"heatmap_url not allowed: {err}")

            heatmap_data_url = resource.export_context.get("heatmap_data_url")
            if not heatmap_data_url:
                raise NotFound("Invalid heatmap export - missing heatmap_data_url")

            heatmap_type = resource.export_context.get("heatmap_type")
            if not heatmap_type:
                raise NotFound("Invalid heatmap export - missing heatmap_type")

            try:
                # Create a scoped JWT to access the heatmap data
                export_access_token = ""
                if resource.created_by and resource.created_by.id:
                    export_access_token = mint_export_renderer_token(
                        user_id=resource.created_by.id,
                        team_id=resource.team_id,
                        exported_asset_id=resource.id,
                        scope="heatmap:read",
                    )

                asset_title = "Heatmap"
                asset_description = f"Heatmap {heatmap_url}"

                exported_data.update(
                    {
                        "type": "heatmap",
                        "heatmap_url": heatmap_url,
                        "heatmap_data_url": heatmap_data_url,
                        "heatmap_type": heatmap_type,
                        "exportToken": export_access_token,
                        "noBorder": True,
                        "heatmap_context": resource.export_context,
                    }
                )

            except Exception:
                raise NotFound("No heatmap found")
        elif isinstance(resource, ExportedAsset) and resource.export_context and resource.export_context.get("source"):
            # Ad-hoc query export (no saved insight): compute the query server-side and inline the
            # result so the exporter page can render `<Query cachedResults={…} />` without POSTing
            # to the query API (which the asset token can't authenticate). The image exporter warms
            # the cache right before rendering, so this is normally a cache hit.
            # Render-once assets: only the exporter's short-lived render token may trigger this compute.
            if self._token_purpose != EXPORTED_ASSET_PURPOSE_RENDER:
                raise NotFound()
            source_query = resource.export_context["source"]
            execution_mode = shared_insights_execution_mode(
                ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
            ).execution_mode
            try:
                query_response = process_query_dict(
                    resource.team,
                    source_query,
                    execution_mode=execution_mode,
                    limit_context=export_limit_context(resource.export_context),
                    # Anonymous render surface; attribute the read to the export owner so
                    # warehouse HogQL access control resolves against their access.
                    user=resource.created_by,
                )
            except Exception as e:
                logger.warning("exported_query_calculation_failed", asset_id=resource.id, exc_info=True)
                capture_exception(e)
                raise NotFound("Query could not be calculated")

            serialized_response: Any = None
            if isinstance(query_response, BaseModel):
                serialized_response = query_response.model_dump(mode="json")
            elif isinstance(query_response, dict):
                serialized_response = query_response
            # `process_query_dict` swallows validation errors and returns a response with `error`
            # populated — don't ship those to the anonymous exporter page.
            if not isinstance(serialized_response, dict) or serialized_response.get("error"):
                logger.warning("exported_query_returned_error", asset_id=resource.id)
                raise NotFound("Query could not be calculated")

            asset_title = "Query"
            exported_data.update(
                {
                    "query": source_query,
                    "query_results": serialized_response,
                    "query_title": resource.export_context.get("title"),
                    "themes": get_themes_for_team(resource.team),
                }
            )
        elif isinstance(resource, SharingConfiguration) and resource.recording_id:
            asset_title = "Session Recording"
            recording_data = session_replay_api.shared_recording_data(
                resource.team_id, str(resource.recording_id), serializer_context=context, create_missing=False
            )
            if recording_data is None:
                raise NotFound()
            exported_data.update({"recording": recording_data})
        elif isinstance(resource, SharingConfiguration) and resource.notebook and not resource.notebook.deleted:
            asset_title = resource.notebook.title or "Notebook"
            asset_description = ""
            notebook_data = NotebookSerializer(resource.notebook, context=context).data
            # Strip unsupported `ph-*` widget attrs before the document leaves the server — the
            # frontend `UnsupportedNodePlaceholder` is UI-only and the raw attrs would otherwise
            # ship to anonymous viewers.
            if isinstance(notebook_data.get("content"), dict):
                notebook_data["content"] = filter_notebook_content_for_sharing(notebook_data["content"])
            # `text_content` is a search-only plain-text projection that may include fragments of
            # the now-stripped nodes.
            notebook_data["text_content"] = None
            exported_data.update({"notebook": notebook_data})
            exported_data.update({"themes": get_themes_for_team(resource.team)})

            referenced_insight_ids = resource.get_connected_insight_ids()
            referenced_insights = (
                list(
                    Insight.objects.filter(
                        id__in=referenced_insight_ids, team__project_id=resource.team.project_id, deleted=False
                    )
                )
                if referenced_insight_ids
                else []
            )
            insights_by_short_id: dict[str, Any] = {}
            if referenced_insights:
                insight_context = {**context, "hide_extra_details": state.get("hideExtraDetails", False)}
                serialized_insights = InsightSerializer(referenced_insights, many=True, context=insight_context).data
                insights_by_short_id = {item["short_id"]: item for item in serialized_insights if item.get("short_id")}
                # Track the view exactly like the dashboard / single-insight branches do.
                for insight in referenced_insights:
                    record_insight_view(insight_id=insight.pk)
            exported_data.update({"insights": insights_by_short_id})
            # Pre-compute every inline (non-saved-insight) `ph-query` node so the shared viewer
            # can seed `cachedResults` on them too — same reason as above (no `/query/` POST).
            exported_data.update(
                {
                    "inline_query_results": _compute_inline_query_results_for_shared_notebook(
                        resource.notebook, resource.team, shared_link_user
                    )
                }
            )
            # Inline cohorts referenced by any saved insights embedded in the notebook so the
            # shared viewer doesn't need to hit /api/cohorts/ (which it can't authenticate against).
            exported_data.update({"cohorts": _collect_cohorts_for_sharing(referenced_insights, resource.team)})
        else:
            raise NotFound("No resource found")

        # Get sharing settings using Pydantic model for validation and defaults
        settings_data = getattr(resource, "settings", {}) or {}
        base_settings = SharingConfigurationSettings.model_validate(settings_data, strict=False)

        # Only check query params for configurations created before SETTINGS_SHIP_DATE
        SETTINGS_SHIP_DATE = "2025-07-31"
        created_before_settings_ship = False
        if isinstance(resource, SharingConfiguration):
            created_before_settings_ship = resource.created_at.strftime("%Y-%m-%d") < SETTINGS_SHIP_DATE

        # Exported assets don't have settings so we can continue to use query params
        can_use_query_params = created_before_settings_ship or not isinstance(resource, SharingConfiguration)

        # Merge query params with base settings if allowed
        if can_use_query_params:
            # Convert query params to dict and merge with base settings
            merged_data = base_settings.model_dump()
            for field_name in base_settings.model_fields.keys():
                if field_name in request.GET:
                    raw_value = request.GET.get(field_name)
                    if field_name == "theme":
                        if raw_value in {"light", "dark", "system"}:
                            merged_data[field_name] = raw_value
                        continue

                    # For legacy boolean settings we support either presence-only params
                    # (`?legend`) or explicit values (`?legend=false`).
                    if raw_value in (None, ""):
                        merged_data[field_name] = True
                        continue

                    lowered = str(raw_value).strip().lower()
                    if lowered in {"1", "true", "yes", "on"}:
                        merged_data[field_name] = True
                    elif lowered in {"0", "false", "no", "off"}:
                        merged_data[field_name] = False
                    else:
                        merged_data[field_name] = True
            final_settings = SharingConfigurationSettings.model_validate(merged_data, strict=False)
        else:
            final_settings = base_settings

        # Apply settings to exported data
        if final_settings.whitelabel and resource.team.organization.is_feature_available(
            AvailableFeature.WHITE_LABELLING
        ):
            exported_data.update({"whitelabel": True})

        if final_settings.noHeader:
            exported_data.update({"noHeader": True})
        if final_settings.showInspector:
            exported_data.update({"showInspector": True})
        if final_settings.legend:
            exported_data.update({"legend": True})
        if final_settings.detailed:
            exported_data.update({"detailed": True})
        if final_settings.hideExtraDetails:
            exported_data.update({"hideExtraDetails": True})
        if final_settings.theme in {"light", "dark", "system"}:
            exported_data.update({"theme": final_settings.theme})

        if request.path.endswith(f".json"):
            # For password-protected POST requests, only return basic metadata and JWT token
            if request.method == "POST" and isinstance(resource, SharingConfiguration) and resource.password_required:
                # Return only the essentials for the frontend to work
                minimal_data = {
                    "type": exported_data.get("type", "scene"),
                    "shareToken": exported_data.get("shareToken"),
                    "whitelabel": exported_data.get("whitelabel", False),
                    "noHeader": exported_data.get("noHeader", False),
                    "showInspector": exported_data.get("showInspector", False),
                    "legend": exported_data.get("legend", False),
                    "detailed": exported_data.get("detailed", False),
                    "theme": exported_data.get("theme"),
                }
                return response.Response(minimal_data)
            return response.Response(exported_data)

        if request.GET.get("force_type"):
            exported_data["type"] = request.GET.get("force_type")

        exported_data["rootClassName"] = f"export-type-{exported_data.get('type', 'unknown')}"
        # Check if this is a JWT authenticated request with JSON Accept header
        if (
            isinstance(resource, SharingConfiguration)
            and resource.password_required
            and isinstance(request.successful_authenticator, SharingPasswordProtectedAuthentication)
            and request.headers.get("Accept") == "application/json"
        ):
            # Return dashboard data as JSON for XHR requests
            return response.Response(exported_data)

        context = {
            "exported_data": json.dumps(exported_data, cls=DjangoJSONEncoder),
            "asset_title": asset_title,
            "asset_description": asset_description,
            "add_safe_og_tags": add_safe_og_tags,
            "add_og_tags": add_og_tags,
            "asset_opengraph_image_url": shared_url_as_png(request.build_absolute_uri()),
        }

        return render_template(
            "exporter.html",
            request=request,
            context=context,
            team_for_public_context=resource.team,
        )

    def exported_asset_for_sharing_configuration(self, resource: SharingConfiguration) -> ExportedAsset | None:
        target = resource.insight or resource.dashboard
        if not target:
            return None

        exported_asset_matches = ExportedAsset.objects.filter(
            team=resource.team,
            insight=resource.insight or None,
            dashboard=resource.dashboard or None,
            export_format=ExportedAsset.ExportFormat.PNG.value,
            export_context={"sharing_configuration_id": resource.pk},
            created_by__isnull=True,
            source_authentication__isnull=True,
        )

        if exported_asset_matches.exists():
            return exported_asset_matches.first()
        else:
            export_asset = export_asset_for_opengraph(resource)

            return export_asset
