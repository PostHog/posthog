from typing import Any

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework_dataclasses.serializers import DataclassSerializer

from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import SessionAuthentication
from posthog.exceptions import Conflict
from posthog.permissions import TeamMemberStrictManagementPermission

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.messaging.backend.facade.categories import (
    MESSAGE_CATEGORY_TYPE_CHOICES,
    MessageCategoryMissing,
    MessageCategoryRow,
    category_key_in_use,
    create_category,
    get_category,
    list_categories,
    update_category,
)
from products.messaging.backend.facade.customerio import (
    CustomerIOConfigConflict,
    CustomerIOConfigIncomplete,
    SyncConfigState,
    TrackConfigState,
    WebhookConfigState,
    get_sync_config_state,
    import_from_customerio,
    import_preferences_csv,
    remove_app_config,
    remove_track_config,
    remove_webhook_config,
    save_customerio_app_key,
    save_track_config,
    save_webhook_config,
)
from products.messaging.backend.presentation.provider_key_budget import (
    is_sendable_key,
    one_import_start,
    one_legacy_customerio_import,
    project_key_check,
    spend_person_key_check,
)

MAX_APP_API_KEY_LENGTH = 512


class MessageCategorySerializer(serializers.Serializer):
    id = serializers.UUIDField(
        read_only=True,
        help_text=(
            "Category ID. Workflow message steps take it as `message_category_id`, and the opt-out of messages "
            "step takes it as its `category_id` input."
        ),
    )
    key = serializers.CharField(
        max_length=64,
        help_text=(
            "Stable identifier for the category, unique within the project, for example `newsletter`. "
            "Opt-out lists and preference imports refer to categories by key. You can't change the key after creation."
        ),
    )
    name = serializers.CharField(max_length=128, help_text="Display name of the category, shown in the PostHog app.")
    description = serializers.CharField(
        allow_blank=True,
        required=False,
        style={"base_template": "textarea.html"},
        help_text="Internal notes about which messages belong to this category. Recipients don't see it.",
    )
    public_description = serializers.CharField(
        allow_blank=True,
        required=False,
        style={"base_template": "textarea.html"},
        help_text="Description that recipients see next to the category on the preferences page.",
    )
    category_type = serializers.ChoiceField(
        choices=MESSAGE_CATEGORY_TYPE_CHOICES,
        required=False,
        help_text=(
            "`marketing` (the default): recipients can opt out of it, and sends skip recipients who did. "
            "`transactional`: for messages a recipient must get, such as receipts or password resets. "
            "Sends ignore opt-outs, and the category doesn't appear on the preferences page. "
            "Set `message_category_type` on a workflow message step to the type of its category."
        ),
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When the category was created.")
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the category was last changed.")
    created_by = serializers.IntegerField(
        source="created_by_id",
        read_only=True,
        allow_null=True,
        help_text="ID of the user who created the category. Null when the user no longer exists.",
    )
    deleted = serializers.BooleanField(
        required=False,
        help_text="Set to true to archive the category. Archived categories don't appear in lists.",
    )

    def validate(self, data):
        if self.instance is None:
            # Ensure key is unique per team for new instances
            if category_key_in_use(self.context["team_id"], data["key"]):
                raise serializers.ValidationError({"key": "A message category with this key already exists."})
        else:
            if "key" in data and hasattr(self.instance, "key") and data["key"] != self.instance.key:
                raise serializers.ValidationError({"key": "The key field cannot be updated after creation."})
        return data


class CustomerIOImportSerializer(serializers.Serializer):
    """Serializer for Customer.io import request"""

    app_api_key = serializers.CharField(required=True, help_text="Customer.io App API Key")


class SyncConfigStateSerializer(DataclassSerializer):
    class Meta:
        dataclass = SyncConfigState


class WebhookConfigStateSerializer(DataclassSerializer):
    class Meta:
        dataclass = WebhookConfigState


class TrackConfigStateSerializer(DataclassSerializer):
    class Meta:
        dataclass = TrackConfigState


CATEGORY_ID_PARAMETER = OpenApiParameter(
    name="id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description="A UUID string identifying this message category.",
)


@extend_schema(extensions={"x-swagger-tag": "email_subscriptions"})
@extend_schema_view(
    retrieve=extend_schema(parameters=[CATEGORY_ID_PARAMETER]),
    update=extend_schema(parameters=[CATEGORY_ID_PARAMETER]),
    partial_update=extend_schema(parameters=[CATEGORY_ID_PARAMETER]),
    destroy=extend_schema(parameters=[CATEGORY_ID_PARAMETER]),
)
class MessageCategoryViewSet(
    TeamAndOrgViewSetMixin,
    ForbidDestroyModel,
    viewsets.ModelViewSet,
):
    scope_object = "hog_flow"
    # Categories are team-wide and belong to no single workflow. Without this, a member with access
    # to one workflow could read and rewrite every category, because the permission falls back to
    # "has access to any hog_flow object".
    requires_resource_level_access = True
    # The default read and write actions cover the category CRUD. The Customer.io actions below are
    # in neither list, so API keys can't call them and they stay session-only: they store and
    # remove third-party credentials.

    serializer_class = MessageCategorySerializer

    def _category(self) -> MessageCategoryRow:
        # Categories have no object-level access rules, so a team-scoped lookup is the whole check.
        try:
            return get_category(self.team_id, self.kwargs["pk"])
        except MessageCategoryMissing:
            raise NotFound()

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        categories = list_categories(self.team_id)
        # The paginator only needs len() and slicing, which the facade's sequence provides.
        page = self.paginate_queryset(categories)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(categories, many=True).data)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(self.get_serializer(self._category()).data)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        category = create_category(self.team_id, request.user.id, serializer.validated_data)
        data = self.get_serializer(category).data
        return Response(data, status=status.HTTP_201_CREATED, headers=self.get_success_headers(data))

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        partial = kwargs.pop("partial", False)
        category = self._category()
        serializer = self.get_serializer(category, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        updated = update_category(self.team_id, category.id, serializer.validated_data)
        return Response(self.get_serializer(updated).data)

    @action(detail=False, methods=["post"])
    def import_from_customerio(self, request, **kwargs):
        """
        Import subscription topics and globally unsubscribed users from Customer.io API.
        Persists the App API key in Integration(kind="customerio-app").
        If no app_api_key is provided, reuses the stored Integration key.
        """
        # Read and check the body first, so a request that can't be read costs nothing and holds no claim.
        app_api_key = request.data.get("app_api_key")
        if app_api_key is not None and not isinstance(app_api_key, str):
            return Response({"error": "app_api_key must be a string."}, status=status.HTTP_400_BAD_REQUEST)
        if app_api_key and len(app_api_key) > MAX_APP_API_KEY_LENGTH:
            return Response({"error": "The App API key is too long."}, status=status.HTTP_400_BAD_REQUEST)
        if app_api_key and not isinstance(request.successful_authenticator, SessionAuthentication):
            # This older import has only ever been started from the opt-outs page, so only a signed-in person sends a key.
            return Response(
                {"error": "Paste the App API key in PostHog under Workflows, Opt-outs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        app_api_key = app_api_key.strip() if app_api_key else None
        if app_api_key and not is_sendable_key(app_api_key):
            return Response(
                {"error": "The App API key has a line break or another character a key can't contain."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if app_api_key and not authorization.check(
            resource=Resource(type=ResourceType.INTEGRATION, project_id=self.team_id), action=Action.EDIT
        ):
            # The key is saved as the project's integration, as the provider import's start checks too.
            return Response(
                {"error": "You need edit access to integrations to save a Customer.io key."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if app_api_key and not TeamMemberStrictManagementPermission().has_permission(request, self):
            return Response(
                {"error": "Only project admins can save a Customer.io key."}, status=status.HTTP_403_FORBIDDEN
            )
        spend_person_key_check(
            request.user.id,
            self.team_id,
            "session" if isinstance(request.successful_authenticator, SessionAuthentication) else "token",
            "start",
        )
        try:
            with (
                one_legacy_customerio_import(self.team_id),
                project_key_check(
                    self.team_id,
                    "start",
                    provider_not_reached=lambda e: isinstance(
                        e, CustomerIOConfigIncomplete | CustomerIOConfigConflict | Conflict
                    ),
                ),
            ):
                # A background import writes the same key, so it waits while the key is saved, not during the sync.
                with one_import_start(self.team_id, "customerio"):
                    save_customerio_app_key(self.team_id, app_api_key, request.user.id)
                result = import_from_customerio(self.team_id, request.user.id)
        except CustomerIOConfigIncomplete as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except CustomerIOConfigConflict as e:
            return Response({"error": str(e)}, status=status.HTTP_409_CONFLICT)

        # Return the result directly
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=False, methods=["get"])
    def optout_sync_config(self, request, **kwargs):
        """
        Get the Customer.io sync configuration state for this team.
        Used by the frontend to derive step completion.
        """
        state = get_sync_config_state(self.team_id)
        return Response(SyncConfigStateSerializer(state).data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["delete"])
    def remove_customerio_app_config(self, request, **kwargs):
        """Remove the Customer.io App API integration and reset import state."""
        remove_app_config(self.team_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["post"])
    def save_webhook_config(self, request, **kwargs):
        """
        Save webhook signing secret and/or toggle the Customer.io webhook sync.

        Accepts:
          - webhook_signing_secret (optional): set on first creation only
          - webhook_enabled (required): enable or disable the webhook
        """
        signing_secret = request.data.get("webhook_signing_secret")
        enabled = bool(request.data.get("webhook_enabled", False))

        try:
            state = save_webhook_config(self.team_id, signing_secret, enabled, request.user.id)
        except CustomerIOConfigConflict as e:
            return Response({"error": str(e)}, status=status.HTTP_409_CONFLICT)
        except CustomerIOConfigIncomplete as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(WebhookConfigStateSerializer(state).data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["delete"])
    def remove_webhook_config(self, request, **kwargs):
        """Remove the Customer.io webhook integration and reset inbound sync state."""
        remove_webhook_config(self.team_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["post"])
    def save_track_config(self, request, **kwargs):
        """
        Save Customer.io Track API credentials and/or toggle outbound sync.

        Accepts:
          - site_id (optional): set on first creation only
          - api_key (optional): set on first creation only
          - region (optional): "us" or "eu", set on first creation only
          - track_enabled (required): enable or disable outbound sync
        """
        site_id = request.data.get("site_id")
        api_key = request.data.get("api_key")
        region = request.data.get("region", "us")
        enabled = bool(request.data.get("track_enabled", False))

        try:
            state = save_track_config(self.team_id, site_id, api_key, region, enabled, request.user.id)
        except CustomerIOConfigConflict as e:
            return Response({"error": str(e)}, status=status.HTTP_409_CONFLICT)
        except CustomerIOConfigIncomplete as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(TrackConfigStateSerializer(state).data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["delete"])
    def remove_track_config(self, request, **kwargs):
        """Remove the Customer.io Track API integration and reset outbound sync state."""
        remove_track_config(self.team_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    def import_preferences_csv(self, request, **kwargs):
        """
        Import customer preferences from CSV file
        Expected CSV columns: id, email, unsubscribed, cio_subscription_preferences
        """
        csv_file = request.FILES.get("csv_file")

        if not csv_file:
            return Response({"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST)

        # Validate file type
        if not csv_file.name.endswith(".csv"):
            return Response({"error": "File must be a CSV"}, status=status.HTTP_400_BAD_REQUEST)

        # Size limit (10MB)
        max_size = 10 * 1024 * 1024
        if csv_file.size > max_size:
            return Response(
                {"error": f"File too large. Maximum size is 10MB, your file is {csv_file.size / (1024 * 1024):.1f}MB"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = import_preferences_csv(self.team_id, csv_file, request.user.id)

        return Response(result, status=status.HTTP_200_OK)
