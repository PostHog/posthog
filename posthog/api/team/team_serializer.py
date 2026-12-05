"""The main serializer for project settings."""

from typing import Any, Literal, cast
from uuid import UUID

from django.conf import settings
from django.db import models
from django.utils import timezone

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from opentelemetry import trace
from rest_framework import exceptions, serializers
from rest_framework.fields import empty
from rest_framework.request import Request

from posthog import cloud_utils
from posthog.api.utils import validate_authorized_url_wildcards
from posthog.auth import WorkloadAccessTokenAuthentication
from posthog.constants import AvailableFeature
from posthog.geoip import get_geoip_properties
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Detail, dict_changes_between, log_activity
from posthog.models.group_type_mapping import cached_group_types_for_team
from posthog.models.organization import OrganizationMembership
from posthog.models.product_intent.product_intent import (
    cached_product_intents_for_team,
    enqueue_product_activation_calc_debounced,
)
from posthog.models.team.logs_retention import (
    LOGS_RETENTION_BASE_TIERS_DAYS,
    logs_retention_days_error,
    required_logs_retention_feature,
    retention_update_throttle_error,
)
from posthog.models.team.setup_tasks import SetupTaskId
from posthog.models.team.team import CURRENCY_CODE_CHOICES, DEFAULT_CURRENCY
from posthog.models.team.team_caching import set_team_in_cache
from posthog.models.utils import UUIDT
from posthog.permissions import request_subject
from posthog.user_permissions import UserPermissionsSerializerMixin
from posthog.utils import get_instance_region, get_ip_address, get_week_start_for_country_code

from products.access_control.backend.presentation.access_control import UserAccessControlSerializerMixin
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action
from products.cohorts.backend.realtime_limits import max_realtime_cohorts, realtime_cohorts_used
from products.dashboards.backend.facade import api as dashboards_api
from products.dashboards.backend.facade.contracts import DashboardSummary
from products.error_tracking.backend.facade.contracts import ErrorTrackingAIFeature
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.facade.flags import (
    FlagEvaluationsConfig,
    events_lack_new_flag_calls,
    get_flag_evaluations_read_config,
)
from products.feature_flags.backend.realtime_targeting import is_realtime_cohort_flag_targeting_enabled
from products.feature_flags.backend.session_recording_links import locked_replay_gate_write
from products.session_replay.backend.facade.api import (
    parse_feature_to_entitlement,
    retention_violates_entitlement,
    validate_retention_period,
)
from products.session_replay.backend.facade.contracts import VALID_RETENTION_PERIODS

from . import (
    conversations_settings,
    live_events,
    marketing_config,
    query_modifiers,
    session_recording_settings,
    settings_validation,
    team_config,
)

tracer = trace.get_tracer(__name__)


# Credentials a project response carries that outlive a workload token: the heatmaps
# screenshot secret and the 7-day live events token. A workload token acts as the
# organization owner, so without this a workload could read one and keep access after
# its token expires. The public project token (`api_token`) stays.
TEAM_SECRET_FIELDS_HIDDEN_FROM_WORKLOAD_TOKENS = (
    "heatmaps_screenshot_secret",
    "live_events_token",
)


def hide_team_secrets_from_workload_tokens(representation: dict[str, Any], request: Request | None) -> dict[str, Any]:
    # The page-load path passes a plain Django request, which has no authenticator.
    if isinstance(getattr(request, "successful_authenticator", None), WorkloadAccessTokenAuthentication):
        for field in TEAM_SECRET_FIELDS_HIDDEN_FROM_WORKLOAD_TOKENS:
            representation.pop(field, None)
    return representation


def flag_evaluations_read_config_for(
    context: dict[str, Any], organization_id: UUID, team_id: int
) -> FlagEvaluationsConfig:
    # Two fields read the config. A list serializes every object with one context, so one lookup serves the list.
    configs: dict[UUID, FlagEvaluationsConfig] = context.setdefault("flag_evaluations_read_configs", {})
    if organization_id not in configs:
        configs[organization_id] = get_flag_evaluations_read_config(organization_id, team_id=team_id)
    return configs[organization_id]


class RealtimeCohortsAccess(models.TextChoices):
    OFF = "off", "Off"
    SERVING = "serving", "Serving"


class TeamRealtimeCohortsSerializer(serializers.Serializer):
    access = serializers.ChoiceField(
        choices=RealtimeCohortsAccess.choices,
        help_text="`serving` when the request's user sees real-time cohorts in this project: whether feature flags "
        "can target each cohort, and the control to turn real-time on and off for it. `off` otherwise.",
    )
    cohorts_used = serializers.IntegerField(
        allow_null=True,
        help_text="How many cohorts in this project have real-time on. Null when `access` is `off`.",
    )
    max_cohorts = serializers.IntegerField(
        allow_null=True,
        help_text="How many cohorts in this project the plan allows to have real-time on. Null when `access` is `off`, "
        "or when the plan sets no limit.",
    )


def realtime_cohorts_for_request(request: Request | None, team: Team) -> dict[str, str | int | None]:
    if not is_realtime_cohort_flag_targeting_enabled(request, team=team, only_evaluate_locally=True):
        return {"access": RealtimeCohortsAccess.OFF, "cohorts_used": None, "max_cohorts": None}
    return {
        "access": RealtimeCohortsAccess.SERVING,
        "cohorts_used": realtime_cohorts_used(team.parent_team_id or team.id),
        "max_cohorts": max_realtime_cohorts(team.organization),
    }


def available_error_tracking_ai_features(team: Team) -> list[str]:
    from products.error_tracking.backend.facade import api as error_tracking_api

    return [feature.value for feature in error_tracking_api.available_ai_features(team.id)]


AVAILABLE_ERROR_TRACKING_AI_FEATURES_FIELD_SCHEMA = serializers.ListField(
    child=serializers.ChoiceField(choices=ErrorTrackingAIFeature.choices),
    help_text="Error tracking AI features available to this project. Its error tracking settings show a switch for "
    "each one. Empty when the project has none.",
)


REALTIME_COHORTS_FIELD_SCHEMA = TeamRealtimeCohortsSerializer(
    help_text="Real-time cohorts as the request's user sees them in this project."
)


@extend_schema_field(OpenApiTypes.INT)
class HomeTabDashboardField(serializers.Field):
    """A team's product analytics Home tab dashboard as an id, read and checked through the dashboards facade.

    The field reads its own value from the facade, so `Team` needs no `home_tab_dashboard` attribute for it.
    It reads the team from the serializer context (`team_id`), like a `TeamScopedPrimaryKeyRelatedField`, so a
    dashboard of another team is "does not exist". A valid id becomes the dashboard's `DashboardSummary`.
    """

    default_error_messages = {
        "does_not_exist": "Dashboard does not belong to this team.",
        "incorrect_type": "Incorrect type. Expected pk value, received {data_type}.",
    }

    def run_validation(self, data: Any = empty) -> Any:
        # Same as DRF's `RelatedField`: an empty string means no dashboard, so `allow_null` decides.
        if data == "":
            data = None
        return super().run_validation(data)

    def to_internal_value(self, data: Any) -> DashboardSummary:
        if isinstance(data, bool) or not isinstance(data, int | str):
            self.fail("incorrect_type", data_type=type(data).__name__)
        try:
            dashboard_id = int(data)
        except ValueError:
            self.fail("incorrect_type", data_type=type(data).__name__)
        team_id = self.context.get("team_id")
        dashboard = dashboards_api.get_dashboard(team_id=int(team_id), dashboard_id=dashboard_id) if team_id else None
        if dashboard is None:
            self.fail("does_not_exist")
        return dashboard

    def get_attribute(self, instance: Team) -> int | None:
        return dashboards_api.home_tab_dashboard_id(team_id=instance.id)

    def to_representation(self, value: int) -> int:
        return value


class TeamSerializer(serializers.ModelSerializer, UserPermissionsSerializerMixin, UserAccessControlSerializerMixin):
    instance: Team | None
    _group_types_cache: list[dict[str, Any]] | None = None

    effective_membership_level = serializers.SerializerMethodField()
    has_group_types = serializers.SerializerMethodField()
    group_types = serializers.SerializerMethodField()
    live_events_token = serializers.SerializerMethodField()
    product_intents = serializers.SerializerMethodField()
    managed_viewsets = serializers.SerializerMethodField()
    flag_evaluations_mode = serializers.SerializerMethodField(
        help_text=(
            "Which table this project's feature flag usage data is read from. PostHog sets it for the "
            "whole organization. 0 reads the events table. 1 and 2 read the flag_evaluations table. An "
            "organization whose every project reads the native JSON events table reads as 2."
        )
    )
    flag_calls_only_in_flag_evaluations = serializers.SerializerMethodField(
        help_text=(
            "Whether this project's events table holds none of its new $feature_flag_called events, so "
            "they can only be read from the flag_evaluations table."
        )
    )
    realtime_cohorts = serializers.SerializerMethodField()
    available_error_tracking_ai_features = serializers.SerializerMethodField()
    available_setup_task_ids = serializers.SerializerMethodField()
    api_host = serializers.SerializerMethodField(
        help_text=(
            "Host the PostHog SDKs send events to, set as their `api_host` option. It is "
            "`https://us.i.posthog.com` on US Cloud, `https://eu.i.posthog.com` on EU Cloud, "
            "and the instance URL when self-hosted."
        )
    )
    heatmaps_screenshot_secret = serializers.SerializerMethodField(
        help_text=(
            "Value this project's heatmap screenshots send as a cookie scoped to your domain, "
            "so bot protection can allow them. Only project admins can read it; null for "
            "everyone else and when none has been generated."
        ),
    )
    revenue_analytics_config = team_config.TeamRevenueAnalyticsConfigSerializer(required=False)
    marketing_analytics_config = marketing_config.TeamMarketingAnalyticsConfigSerializer(required=False)
    customer_analytics_config = team_config.TeamCustomerAnalyticsConfigSerializer(required=False)
    workflows_config = team_config.TeamWorkflowsConfigSerializer(required=False)
    feature_flag_policy_config = team_config.TeamFeatureFlagPolicyConfigSerializer(
        required=False, help_text=team_config.FEATURE_FLAG_POLICY_CONFIG_HELP_TEXT
    )
    base_currency = serializers.ChoiceField(choices=CURRENCY_CODE_CHOICES, default=DEFAULT_CURRENCY)
    conversations_settings = conversations_settings.ConversationsSettingsField(
        required=False,
        allow_null=True,
        help_text="Settings for Conversations. Must be a JSON object or null.",
    )
    home_tab_dashboard = HomeTabDashboardField(
        required=False,
        allow_null=True,
        help_text=(
            "ID of the dashboard shown on the product analytics Home tab. Null shows the built-in generic view."
        ),
    )

    class Meta:
        model = Team
        fields = (
            "id",
            "uuid",
            "name",
            "access_control",
            "organization",
            "project_id",
            "api_token",
            "created_at",
            "updated_at",
            "ingested_event",
            "default_modifiers",
            "person_on_events_querying_enabled",
            "user_access_level",
            "heatmaps_screenshot_secret",
            # Config fields
            *team_config.TEAM_CONFIG_FIELDS,
            # Computed fields
            "effective_membership_level",
            "has_group_types",
            "group_types",
            "live_events_token",
            "product_intents",
            "managed_viewsets",
            "flag_evaluations_mode",
            "flag_calls_only_in_flag_evaluations",
            "realtime_cohorts",
            "available_error_tracking_ai_features",
            "available_setup_task_ids",
            "api_host",
        )

        read_only_fields = (
            "id",
            "uuid",
            "organization",
            "project_id",
            "api_token",
            "created_at",
            "updated_at",
            "ingested_event",
            "effective_membership_level",
            "has_group_types",
            "group_types",
            "default_modifiers",
            "person_on_events_querying_enabled",
            "live_events_token",
            "user_access_level",
            "product_intents",
            "managed_viewsets",
            "flag_evaluations_mode",
            "flag_calls_only_in_flag_evaluations",
            "realtime_cohorts",
            "available_error_tracking_ai_features",
            "available_setup_task_ids",
            "api_host",
        )

    def get_fields(self) -> dict[str, serializers.Field]:
        if isinstance(self.instance, Team):
            self.context["team_id"] = self.instance.pk
        return super().get_fields()

    def to_representation(self, instance):
        with tracer.start_as_current_span("team_serializer.default_fields"):
            representation = super().to_representation(instance)
        # fallback to the default posthog data theme id, if the color feature isn't available e.g. after a downgrade
        if not instance.organization.is_feature_available(AvailableFeature.DATA_COLOR_THEMES):
            with tracer.start_as_current_span("team_serializer.default_data_theme_fallback"):
                representation["default_data_theme"] = live_events._default_data_color_theme_id()

        return hide_team_secrets_from_workload_tokens(representation, self.context.get("request"))

    @tracer.start_as_current_span("team_serializer.effective_membership_level")
    def get_effective_membership_level(self, team: Team) -> OrganizationMembership.Level | None:
        # TODO: Map from user_access_controls
        return self.user_permissions.team(team).effective_membership_level

    @tracer.start_as_current_span("team_serializer.has_group_types")
    def get_has_group_types(self, team: Team) -> bool:
        return bool(self._get_group_types(team))

    @tracer.start_as_current_span("team_serializer.group_types")
    def get_group_types(self, team: Team) -> list[dict[str, Any]]:
        return self._get_group_types(team)

    def _get_group_types(self, team: Team) -> list[dict[str, Any]]:
        group_types = self._group_types_cache
        if group_types is None:
            group_types = cached_group_types_for_team(team)
            self._group_types_cache = group_types
        return group_types

    @tracer.start_as_current_span("team_serializer.live_events_token")
    def get_live_events_token(self, team: Team) -> str | None:
        return live_events.live_events_token_for_request(team, self.context.get("request"))

    def get_api_host(self, team: Team) -> str:
        return cloud_utils.get_api_host()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_heatmaps_screenshot_secret(self, team: Team) -> str | None:
        return settings_validation.heatmaps_screenshot_secret_for_reader(team, self.user_permissions)

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    @tracer.start_as_current_span("team_serializer.product_intents")
    def get_product_intents(self, obj):
        # Debounce-then-enqueue rather than .delay() on every render. The helper
        # checks a cache key first and skips the broker round-trip entirely if
        # we've already enqueued for this team in the last 24h. 99% of renders
        # become a cache hit; the remaining ones still enqueue exactly as before.
        enqueue_product_activation_calc_debounced(obj.id)
        return cached_product_intents_for_team(obj.id)

    @extend_schema_field(serializers.DictField(child=serializers.BooleanField()))
    @tracer.start_as_current_span("team_serializer.managed_viewsets")
    def get_managed_viewsets(self, obj):
        from products.data_modeling.backend.facade.models import DataWarehouseManagedViewSet
        from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind

        enabled_viewsets = DataWarehouseManagedViewSet.objects.filter(team=obj).values_list("kind", flat=True)
        enabled_set = set(enabled_viewsets)

        return {kind: (kind in enabled_set) for kind, _ in DataWarehouseManagedViewSetKind.choices}

    @extend_schema_field(serializers.ChoiceField(choices=FlagEvaluationsMode.choices))
    def get_flag_evaluations_mode(self, obj: Team) -> int:
        return flag_evaluations_read_config_for(self.context, obj.organization_id, obj.id).mode

    def get_flag_calls_only_in_flag_evaluations(self, obj: Team) -> bool:
        return events_lack_new_flag_calls(
            obj, flag_evaluations_read_config_for(self.context, obj.organization_id, obj.id)
        )

    @extend_schema_field(REALTIME_COHORTS_FIELD_SCHEMA)
    def get_realtime_cohorts(self, obj: Team) -> dict[str, str | int | None]:
        return realtime_cohorts_for_request(self.context.get("request"), obj)

    @extend_schema_field(AVAILABLE_ERROR_TRACKING_AI_FEATURES_FIELD_SCHEMA)
    def get_available_error_tracking_ai_features(self, obj: Team) -> list[str]:
        return available_error_tracking_ai_features(obj)

    @extend_schema_field(
        # nosemgrep: choices-need-a-class -- an existing list, moved here unchanged from posthog/api/team.py
        serializers.ListField(child=serializers.ChoiceField(choices=[(e.value, e.value) for e in SetupTaskId]))
    )
    def get_available_setup_task_ids(self, obj) -> list[str]:
        return [e.value for e in SetupTaskId]

    @staticmethod
    def validate_test_account_filters(value: object) -> list[dict[str, object]]:
        return settings_validation.validate_test_account_filters(value)

    @staticmethod
    def validate_path_cleaning_filters(value: object) -> object:
        return settings_validation.validate_path_cleaning_filters(value)

    @staticmethod
    def validate_revenue_analytics_config(value):
        if value is None:
            return None

        if not isinstance(value, dict):
            raise exceptions.ValidationError("Must provide a dictionary or None.")

        serializer = team_config.TeamRevenueAnalyticsConfigSerializer(data=value)
        if not serializer.is_valid():
            raise exceptions.ValidationError(settings_validation._format_serializer_errors(serializer.errors))

        return serializer.validated_data

    @staticmethod
    def validate_marketing_analytics_config(value):
        if value is None:
            return None

        serializer = marketing_config.TeamMarketingAnalyticsConfigSerializer(data=value)
        if not serializer.is_valid():
            raise exceptions.ValidationError(settings_validation._format_serializer_errors(serializer.errors))
        return serializer.validated_data

    @staticmethod
    def validate_customer_analytics_config(value):
        if value is None:
            return None

        serializer = team_config.TeamCustomerAnalyticsConfigSerializer(data=value)
        if not serializer.is_valid():
            raise exceptions.ValidationError(settings_validation._format_serializer_errors(serializer.errors))
        return serializer.validated_data

    def validate_workflows_config(self, value):
        return settings_validation.validate_team_workflows_config(self.instance, value)

    @staticmethod
    def validate_feature_flag_policy_config(value):
        if value is None:
            return None

        serializer = team_config.TeamFeatureFlagPolicyConfigSerializer(data=value)
        if not serializer.is_valid():
            raise exceptions.ValidationError(settings_validation._format_serializer_errors(serializer.errors))
        return serializer.validated_data

    def validate_session_recording_linked_flag(self, value: Any) -> dict | None:
        project_id = self.instance.project_id if self.instance is not None else self.context.get("project_id")
        return session_recording_settings.validate_session_recording_linked_flag(
            value,
            stored=self.instance.session_recording_linked_flag if self.instance is not None else None,
            project_id=project_id,
            user_access_control=self.user_access_control,
        )

    @staticmethod
    def validate_session_recording_trigger_match_type_config(value) -> Literal["all", "any"] | None:
        return session_recording_settings.validate_session_recording_trigger_match_type_config(value)

    @staticmethod
    def validate_session_recording_trigger_groups(value) -> dict | None:
        return session_recording_settings.validate_session_recording_trigger_groups(value)

    @staticmethod
    def validate_session_recording_retention_period(value: Any) -> Literal["30d", "90d", "6m", "1y", "5y"] | None:
        return session_recording_settings.validate_session_recording_retention_period(value)

    @staticmethod
    def validate_session_recording_network_payload_capture_config(value) -> dict | None:
        return session_recording_settings.validate_session_recording_network_payload_capture_config(value)

    @staticmethod
    def validate_session_recording_masking_config(value) -> dict | None:
        return session_recording_settings.validate_session_recording_masking_config(value)

    @staticmethod
    def validate_session_replay_config(value) -> dict | None:
        return session_recording_settings.validate_session_replay_config(value)

    @staticmethod
    def validate_session_replay_ai_summary_config(value: dict | None) -> dict | None:
        return session_recording_settings.validate_session_replay_ai_summary_config(value)

    def validate_access_control(self, value) -> None:
        """Validate that access_control field is not being used as it's deprecated."""
        if value is not None:
            import posthoganalytics

            request = self.context.get("request")
            user = request.user if request else None

            posthoganalytics.capture_exception(
                Exception("Deprecated access control field used"),
                properties={
                    "field": "access_control",
                    "value": str(value),
                    "user_id": user.id if user else None,
                    "team_id": getattr(user, "team_id", None) if user else None,
                },
            )

            raise exceptions.ValidationError(
                "The 'access_control' field has been deprecated and is no longer supported. "
                "Please use the new access control system instead. "
                "For more information, visit: https://posthog.com/docs/settings/access-control"
            )
        return None

    def validate_app_urls(self, value: list[str | None] | None) -> list[str] | None:
        if value is None:
            return value
        urls = [url for url in value if url]
        validate_authorized_url_wildcards(urls)
        return urls

    def validate_recording_domains(self, value: list[str | None] | None) -> list[str] | None:
        if value is None:
            return value
        return [domain for domain in value if domain]

    def validate_conversations_settings(self, value: dict | None) -> dict | None:
        if value is None:
            return value
        existing = getattr(self.instance, "conversations_settings", None) if self.instance is not None else None
        return conversations_settings.validate_conversations_settings(
            value,
            existing=existing if isinstance(existing, dict) else None,
            team_id=self.instance.id if self.instance is not None else None,
        )

    def validate_receive_org_level_activity_logs(self, value: bool | None) -> bool | None:
        if value is None:
            return value

        request = self.context.get("request")
        if not request:
            return value

        if self.instance:
            organization = self.instance.organization
            resource, subject = Resource.organization(organization.id), request_subject(request)
            if not authorization.check(resource=resource, action=Action.VIEW, subject=subject):
                raise exceptions.PermissionDenied("You must be a member of this organization.")
            if not authorization.check(resource=resource, action=Action.EDIT, subject=subject):
                raise exceptions.PermissionDenied(
                    "Only organization owners and admins can modify the receive_org_level_activity_logs setting."
                )

        return value

    def validate_logs_settings(self, value: dict | None) -> dict | None:
        if value is None:
            return value

        if not isinstance(value, dict):
            raise exceptions.ValidationError("logs_settings must be an object or null.")

        if "json_parse_logs_attribute_key" in value:
            attribute_key = value["json_parse_logs_attribute_key"]
            # Length is measured after trimming, matching CharField(trim_whitespace=True,
            # max_length=200) on the logs_config key lists.
            if not isinstance(attribute_key, str) or len(attribute_key.strip()) > 200:
                raise exceptions.ValidationError(
                    "json_parse_logs_attribute_key must be a string of at most 200 characters. "
                    "Use an empty string to disable parsing."
                )
            value["json_parse_logs_attribute_key"] = attribute_key.strip()

        team = (
            self.instance.passthrough_team
            if self.instance is not None and hasattr(self.instance, "passthrough_team")
            else self.instance
        )

        logs_settings = team.logs_settings if team is not None else None
        old_retention = logs_settings.get("retention_days") if logs_settings else None

        new_retention = value.get("retention_days")
        if new_retention is not None and (isinstance(new_retention, bool) or not isinstance(new_retention, int)):
            raise exceptions.ValidationError("retention_days must be an integer")

        # Only a changed period is checked against the flag and the entitlement. Unrelated settings
        # updates send the stored period back, and must not fail when the flag is turned off later.
        if new_retention is not None and old_retention != new_retention:
            # Only evaluate the flag for values outside the base tiers, so the common path makes no flag call.
            custom_enabled = new_retention not in LOGS_RETENTION_BASE_TIERS_DAYS and (
                settings_validation._custom_logs_retention_enabled(self, team)
            )
            error = logs_retention_days_error(new_retention, custom_retention_enabled=custom_enabled)
            if error:
                raise exceptions.ValidationError(error)

            required_feature = required_logs_retention_feature(new_retention)
            if required_feature:
                organization = settings_validation._get_organization_for_logs_settings_check(self)
                if organization is None or not organization.is_feature_available(required_feature):
                    raise exceptions.PermissionDenied(
                        f"This organization does not have permission to set Logs retention to {new_retention} days."
                    )

        # Only validate retention throttling if we have an existing retention setting
        if self.instance and logs_settings:
            old_last_updated = logs_settings.get("retention_last_updated")

            # Check if retention_days is being changed
            if new_retention is not None and old_retention != new_retention:
                value["retention_last_updated"] = timezone.now().isoformat()
                throttle_error = retention_update_throttle_error(old_last_updated)
                if throttle_error:
                    raise exceptions.ValidationError(throttle_error)

        return value

    def validate_modifiers(self, value: dict | None) -> dict | None:
        value = query_modifiers.validate_modifiers(value)
        query_modifiers.validate_session_table_version(
            value,
            stored=self.instance.modifiers if self.instance else None,
            team_id=self.instance.pk if self.instance else None,
        )
        return value

    def validate_proactive_tasks_enabled(self, value: bool | None) -> bool | None:
        if not value or settings.DEBUG:
            return value

        # Only team ID 2 in US region can enable proactive tasks
        if self.instance and self.instance.id == 2 and get_instance_region() == "US":
            return value

        raise exceptions.PermissionDenied("Proactive tasks can only be enabled for authorized teams.")

    def validate(self, attrs: Any) -> Any:
        attrs = settings_validation.validate_team_attrs(attrs, self.context["view"], self.instance)
        return super().validate(attrs)

    def create(self, validated_data: dict[str, Any], **kwargs) -> Team:
        request = self.context["request"]
        if self.context["project_id"] not in self.user_permissions.project_ids_visible_for_user:
            raise exceptions.NotFound("Project not found.")
        validated_data["project_id"] = self.context["project_id"]
        serializers.raise_errors_on_nested_writes("create", self, validated_data)

        if "week_start_day" not in validated_data:
            country_code = get_geoip_properties(get_ip_address(request)).get("$geoip_country_code", None)
            if country_code:
                week_start_day_for_user_ip_location = get_week_start_for_country_code(country_code)
                # get_week_start_for_country_code() also returns 6 for countries where the week starts on Saturday,
                # but ClickHouse doesn't support Saturday as the first day of the week, so we fall back to Sunday
                validated_data["week_start_day"] = 1 if week_start_day_for_user_ip_location == 1 else 0

        if "session_recording_masking_config" in validated_data:
            validated_data["session_recording_masking_config"] = (
                session_recording_settings.merge_session_recording_masking_config(
                    validated_data["session_recording_masking_config"], None
                )
            )

        team = Team.objects.create_with_data(
            initiating_user=request.user,
            organization=self.context["view"].organization,
            **validated_data,
        )

        request.user.current_team = team
        request.user.current_organization_id = team.organization_id
        request.user.team = request.user.current_team  # Update cached property
        request.user.save()

        log_activity(
            organization_id=team.organization_id,
            team_id=team.pk,
            user=request.user,
            was_impersonated=is_impersonated(request),
            scope="Team",
            item_id=team.pk,
            activity="created",
            detail=Detail(name=str(team.name)),
        )

        return team

    def update(self, instance: Team, validated_data: dict[str, Any]) -> Team:
        before_update = instance.__dict__.copy()
        # The settings patch persisted under lock below must not be written again from the
        # stale request snapshot; the token handler can add the key later, so capture the
        # client's intent now.
        patch_conversations_settings = "conversations_settings" in validated_data
        # Captured before the locked block pops the keys, so the refresh/re-cache step
        # below still knows this request touched the team row.
        conversations_lock_applied = patch_conversations_settings or "conversations_enabled" in validated_data
        if "home_tab_dashboard" in validated_data:
            before_update["home_tab_dashboard"] = dashboards_api.home_tab_dashboard_id(team_id=instance.id)

        # Should be validated already, but let's be extra sure
        if config_data := validated_data.pop("revenue_analytics_config", None):
            self._update_revenue_analytics_config(instance, config_data)

        if config_data := validated_data.pop("marketing_analytics_config", None):
            self._update_marketing_analytics_config(instance, config_data)

        if config_data := validated_data.pop("customer_analytics_config", None):
            self._update_customer_analytics_config(instance, config_data)

        if config_data := validated_data.pop("workflows_config", None):
            self._update_workflows_config(instance, config_data)

        if config_data := validated_data.pop("feature_flag_policy_config", None):
            self._update_feature_flag_policy_config(instance, config_data)

        # Lives on a Team extension, not a Team column, so it can't flow through the generic
        # save(update_fields=...) loop below.
        if "home_tab_dashboard" in validated_data:
            dashboard = validated_data.pop("home_tab_dashboard")
            home_tab_dashboard_id = dashboard.id if dashboard else None
            dashboards_api.set_home_tab_dashboard(team_id=instance.id, dashboard_id=home_tab_dashboard_id)

        if "session_recording_retention_period" in validated_data:
            self._verify_update_session_recording_retention_period(
                instance, validated_data["session_recording_retention_period"]
            )

        if "survey_config" in validated_data:
            if instance.survey_config is not None and validated_data.get("survey_config") is not None:
                validated_data["survey_config"] = {
                    **instance.survey_config,
                    **validated_data["survey_config"],
                }

            if validated_data.get("survey_config") is None:
                del before_update["survey_config"]

            survey_config_changes_between = dict_changes_between(
                "Survey",
                before_update.get("survey_config", {}),
                validated_data.get("survey_config", {}),
                use_field_exclusions=True,
            )

            if survey_config_changes_between:
                log_activity(
                    organization_id=cast(UUIDT, instance.organization_id),
                    team_id=instance.pk,
                    user=cast(User, self.context["request"].user),
                    was_impersonated=is_impersonated(self.context["request"]),
                    scope="Survey",
                    item_id="",
                    activity="updated",
                    detail=Detail(
                        name="global survey appearance",
                        changes=survey_config_changes_between,
                    ),
                )

        if (
            "session_replay_config" in validated_data
            and validated_data["session_replay_config"] is not None
            and instance.session_replay_config is not None
        ):
            # for session_replay_config and its top level keys we merge existing settings with new settings
            # this way we don't always have to receive the entire settings object to change one setting
            # so for each key in validated_data["session_replay_config"] we merge it with the existing settings
            # and then merge any top level keys that weren't provided

            for key, value in validated_data["session_replay_config"].items():
                if key in instance.session_replay_config:
                    # if they're both dicts then we merge them, otherwise, the new value overwrites the old
                    if isinstance(instance.session_replay_config[key], dict) and isinstance(
                        validated_data["session_replay_config"][key], dict
                    ):
                        validated_data["session_replay_config"][key] = {
                            **instance.session_replay_config[key],  # existing values
                            **value,  # and new values on top
                        }

            # then also add back in any keys that exist but are not in the provided data
            validated_data["session_replay_config"] = {
                **instance.session_replay_config,
                **validated_data["session_replay_config"],
            }

        if "session_recording_masking_config" in validated_data:
            validated_data["session_recording_masking_config"] = (
                session_recording_settings.merge_session_recording_masking_config(
                    validated_data["session_recording_masking_config"], instance.session_recording_masking_config
                )
            )

        # Merge modifiers with existing values so that updating one modifier doesn't wipe out others
        if "modifiers" in validated_data:
            validated_data["modifiers"] = query_modifiers.merge_modifiers(
                validated_data["modifiers"], instance.modifiers
            )

        # Persist only the fields this request changes. A full-row save() writes back every
        # column from this request's snapshot of the team, so two concurrent PATCHes clobber
        # each other — e.g. an `onboarding_tasks` PATCH racing the onboarding-completion PATCH
        # erased `has_completed_onboarding_for` and reverted `completed_snippet_onboarding`,
        # bouncing freshly onboarded users back into onboarding.
        with locked_replay_gate_write(
            instance,
            validated_data,
            self.user_access_control,
            can_read_flags=session_recording_settings.can_read_feature_flags(self.context.get("request")),
        ):
            other_team_fields = [
                attr for attr in validated_data if attr not in conversations_settings.LOCKED_CONVERSATIONS_COLUMNS
            ]
            for attr in other_team_fields:
                setattr(instance, attr, validated_data[attr])

            # Merge conversations_settings under a lock; a null clear still keeps the managed keys.
            if conversations_lock_applied:
                locked_conversations = conversations_settings.merge_conversations_settings_locked(
                    instance, validated_data, patch_conversations_settings, other_team_fields
                )
                # The locked re-read is newer than the snapshot, so a concurrent write is not logged as this user's.
                before_update["conversations_settings"] = locked_conversations["conversations_settings"]
                before_update["conversations_enabled"] = locked_conversations["conversations_enabled"]
            elif other_team_fields:
                # auto_now fields only refresh when included in update_fields
                instance.save(update_fields=[*other_team_fields, "updated_at"])
        # Snapshot before the cache refresh below so the audit diff only reflects this
        # request's writes, not fields a concurrent request changed.
        after_update = instance.__dict__.copy()
        if "home_tab_dashboard" in before_update:
            after_update["home_tab_dashboard"] = home_tab_dashboard_id
        if other_team_fields or conversations_lock_applied:
            # The in-memory instance may hold stale values for fields a concurrent request
            # changed, and the post-save receiver has already cached that snapshot. Reload
            # and re-cache so the team cache reflects the merged row.
            instance.refresh_from_db()
            set_team_in_cache(instance.api_token, instance)
        updated_team = instance

        changes = dict_changes_between("Team", before_update, after_update, use_field_exclusions=True)

        log_activity(
            organization_id=cast(UUIDT, instance.organization_id),
            team_id=instance.pk,
            user=cast(User, self.context["request"].user),
            was_impersonated=is_impersonated(self.context["request"]),
            scope="Team",
            item_id=instance.pk,
            activity="updated",
            detail=Detail(
                name=str(instance.name),
                changes=changes,
            ),
        )

        conversations_settings.report_conversations_settings_changes(
            cast(User, self.context["request"].user),
            before_update.get("conversations_settings"),
            after_update.get("conversations_settings"),
            updated_team,
        )

        return updated_team

    def _update_revenue_analytics_config(self, instance: Team, validated_data: dict[str, Any]) -> Team:
        # Capture old config before saving
        old_config = {
            "events": [event.model_dump() for event in (instance.revenue_analytics_config.events or [])],
            "filter_test_accounts": instance.revenue_analytics_config.filter_test_accounts,
        }

        serializer = team_config.TeamRevenueAnalyticsConfigSerializer(
            instance.revenue_analytics_config,
            data=validated_data,
            partial=True,
            context={**self.context, "user_access_control": self.user_access_control},
        )
        if not serializer.is_valid():
            raise serializers.ValidationError(settings_validation._format_serializer_errors(serializer.errors))

        serializer.save()

        # Log activity for revenue analytics config changes
        new_config = {
            "events": validated_data.get("events", []),
            "filter_test_accounts": validated_data.get("filter_test_accounts", False),
        }

        self._capture_diff(instance, "revenue_analytics_config", old_config, new_config)

        if "events" in validated_data:
            from products.data_modeling.backend.facade.models import DataWarehouseManagedViewSet
            from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind

            managed_viewset, _ = DataWarehouseManagedViewSet.objects.get_or_create(
                team=instance,
                kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS,
            )
            managed_viewset.sync_views()

        return instance

    def _update_marketing_analytics_config(self, instance: Team, validated_data: dict[str, Any]) -> Team:
        # Capture the old config before saving
        old_config = {
            "sources_map": (
                instance.marketing_analytics_config.sources_map.copy()
                if instance.marketing_analytics_config.sources_map
                else {}
            ),
            "attribution_window_days": instance.marketing_analytics_config.attribution_window_days,
            "attribution_mode": instance.marketing_analytics_config.attribution_mode,
            "filter_test_accounts": instance.marketing_analytics_config.filter_test_accounts,
            # Add other fields as they're added to the model
            # "conversion_goals": instance.marketing_analytics_config.conversion_goals.copy() if instance.marketing_analytics_config.conversion_goals else [],
        }

        marketing_serializer = marketing_config.TeamMarketingAnalyticsConfigSerializer(
            instance.marketing_analytics_config,
            data=validated_data,
            partial=True,
            context={**self.context, "user_access_control": self.user_access_control},
        )
        if not marketing_serializer.is_valid():
            raise serializers.ValidationError(
                settings_validation._format_serializer_errors(marketing_serializer.errors)
            )

        marketing_serializer.save()

        # Log activity for marketing analytics config changes
        new_config = {
            "sources_map": validated_data.get("sources_map", {}),
            "attribution_window_days": validated_data.get("attribution_window_days"),
            "attribution_mode": validated_data.get("attribution_mode"),
            "filter_test_accounts": validated_data.get("filter_test_accounts"),
            # Add other fields as they're added to the model
            # "conversion_goals": validated_data.get("conversion_goals", []),
        }

        self._capture_diff(instance, "marketing_analytics_config", old_config, new_config)
        return instance

    def _update_customer_analytics_config(self, instance: Team, validated_data: dict[str, Any]) -> Team:
        old_config = {
            "activity_event": instance.customer_analytics_config.activity_event,
            "signup_pageview_event": instance.customer_analytics_config.signup_pageview_event,
            "signup_event": instance.customer_analytics_config.signup_event,
            "subscription_event": instance.customer_analytics_config.subscription_event,
            "payment_event": instance.customer_analytics_config.payment_event,
            "account_group_type_index": instance.customer_analytics_config.account_group_type_index,
            "default_pinned_properties": instance.customer_analytics_config.default_pinned_properties,
            "role_default_pinned_properties": instance.customer_analytics_config.role_default_pinned_properties,
        }

        serializer = team_config.TeamCustomerAnalyticsConfigSerializer(
            instance.customer_analytics_config,
            data=validated_data,
            partial=True,
            context={**self.context, "user_access_control": self.user_access_control},
        )
        if not serializer.is_valid():
            raise serializers.ValidationError(settings_validation._format_serializer_errors(serializer.errors))

        serializer.save()

        new_config = {
            field: getattr(instance.customer_analytics_config, field)
            for field in team_config.TeamCustomerAnalyticsConfigSerializer.Meta.fields
        }
        self._capture_diff(instance, "customer_analytics_config", old_config, new_config)
        return instance

    def _update_workflows_config(self, instance: Team, validated_data: dict[str, Any]) -> Team:
        team_config.drop_cached_workflows_config(instance)
        old_config = {
            field: getattr(instance.workflows_config, field)
            for field in team_config.TeamWorkflowsConfigSerializer.Meta.fields
        }

        serializer = team_config.TeamWorkflowsConfigSerializer(
            instance.workflows_config,
            data=validated_data,
            partial=True,
            context={**self.context, "user_access_control": self.user_access_control},
        )
        if not serializer.is_valid():
            raise serializers.ValidationError(settings_validation._format_serializer_errors(serializer.errors))

        serializer.save()

        new_config = {
            field: getattr(instance.workflows_config, field)
            for field in team_config.TeamWorkflowsConfigSerializer.Meta.fields
        }
        self._capture_diff(instance, "workflows_config", old_config, new_config)
        return instance

    def _update_feature_flag_policy_config(self, instance: Team, validated_data: dict[str, Any]) -> Team:
        old_config = {
            field: getattr(instance.feature_flag_policy_config, field)
            for field in team_config.TeamFeatureFlagPolicyConfigSerializer.Meta.fields
        }

        serializer = team_config.TeamFeatureFlagPolicyConfigSerializer(
            instance.feature_flag_policy_config,
            data=validated_data,
            partial=True,
            context={**self.context, "user_access_control": self.user_access_control},
        )
        if not serializer.is_valid():
            raise serializers.ValidationError(settings_validation._format_serializer_errors(serializer.errors))

        serializer.save()

        new_config = {
            field: getattr(instance.feature_flag_policy_config, field)
            for field in team_config.TeamFeatureFlagPolicyConfigSerializer.Meta.fields
        }
        self._capture_diff(instance, "feature_flag_policy_config", old_config, new_config)
        return instance

    def _verify_update_session_recording_retention_period(self, instance: Team, new_retention_period: str):
        retention_feature = instance.organization.get_available_feature(AvailableFeature.SESSION_REPLAY_DATA_RETENTION)
        highest_retention_entitlement = parse_feature_to_entitlement(retention_feature)

        if highest_retention_entitlement is None:
            raise exceptions.APIException(detail="Invalid retention entitlement.")  # HTTP 500

        # Should be validated already, but let's be extra sure to avoid IndexErrors below
        if not validate_retention_period(new_retention_period):
            raise exceptions.ValidationError(  # HTTP 400
                f"Must provide a valid retention period. Options are: {VALID_RETENTION_PERIODS}."
            )

        if retention_violates_entitlement(new_retention_period, highest_retention_entitlement):
            raise exceptions.PermissionDenied(  # HTTP 403
                f"This organization does not have permission to set retention period of length '{new_retention_period}' - longest allowable retention period is '{highest_retention_entitlement}'."
            )

    def _capture_diff(self, instance: Team, key: str, before: dict, after: dict):
        changes = dict_changes_between(
            "Team",
            {key: before},
            {key: after},
            use_field_exclusions=True,
        )

        if changes:
            log_activity(
                organization_id=cast(UUIDT, instance.organization_id),
                team_id=instance.pk,
                user=cast(User, self.context["request"].user),
                was_impersonated=is_impersonated(self.context["request"]),
                scope="Team",
                item_id=instance.pk,
                activity="updated",
                detail=Detail(name=str(instance.name), changes=changes),
            )


class EvaluationContextSuggestionRequestSerializer(serializers.Serializer):
    context_name = serializers.CharField(
        max_length=255,
        help_text=(
            "Name of the evaluation context to hide from (POST) or restore to (DELETE) "
            "the flag editor's suggestion list. Case-insensitive and whitespace-trimmed."
        ),
    )


class EvaluationContextSuggestionResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether the suggestion visibility change was applied.")
    name = serializers.CharField(help_text="Normalized name of the affected evaluation context.")
    hidden_from_suggestions = serializers.BooleanField(
        help_text="Whether the context is now hidden from the flag editor's suggestion list."
    )
