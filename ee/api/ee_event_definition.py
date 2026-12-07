from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models import Model
from django.utils import timezone

import posthoganalytics
from drf_spectacular.extensions import OpenApiSerializerExtension
from rest_framework import exceptions, serializers

from posthog.api.object_media_preview import visible_previews, with_preview_media
from posthog.api.shared import UserBasicSerializer
from posthog.api.tagged_item import TaggedItemSerializerMixin
from posthog.event_usage import groups
from posthog.models import ObjectMediaPreview, User
from posthog.models.organization import OrganizationMembership
from posthog.taxonomy.definition_metadata_view import attach_metadata_users, with_metadata
from posthog.taxonomy.query_usage import QueryUsageFieldMixin

from products.event_definitions.backend.facade.api import update_definition_metadata
from products.event_definitions.backend.facade.contracts import DefinitionMetadataChange
from products.event_definitions.backend.facade.enums import SchemaEnforcementMode
from products.event_definitions.backend.models import EventDefinition

# The serializer fields that live in the metadata table, with the metadata field each one writes
METADATA_FIELDS = {
    "owner": "owner_id",
    "description": "description",
    "verified": "verified",
    "verified_at": "verified_at",
    "verified_by": "verified_by_id",
    "hidden": "hidden",
    "default_columns": "default_columns",
}


def split_definition_update(validated_data: dict) -> DefinitionMetadataChange:
    """The metadata fields and the definition fields of a validated update, with users by id."""
    metadata: dict[str, object] = {}
    definition: dict[str, object] = {}
    for name, value in validated_data.items():
        if name in METADATA_FIELDS:
            metadata[METADATA_FIELDS[name]] = value.pk if isinstance(value, Model) else value
        else:
            definition[name] = value
    return DefinitionMetadataChange(metadata=metadata, definition=definition)


if TYPE_CHECKING:
    from drf_spectacular.openapi import AutoSchema
    from drf_spectacular.utils import Direction


class EnterpriseEventDefinitionSerializerExtension(OpenApiSerializerExtension):
    """Documents `owner` as a user ID in request bodies, and as the user object that `to_representation` returns."""

    target_class = "ee.api.ee_event_definition.EnterpriseEventDefinitionSerializer"

    def get_name(self, auto_schema: "AutoSchema", direction: "Direction") -> str | None:
        # One component cannot describe both `owner` shapes. A PATCH body already gets its own "Patched"
        # component, so only POST and PUT bodies need a name apart from the response.
        if direction == "request" and not getattr(self.target, "partial", False):
            return "EnterpriseEventDefinitionRequest"
        return None

    def map_serializer(self, auto_schema: "AutoSchema", direction: "Direction") -> dict[str, object]:
        schema: dict = auto_schema._map_serializer(self.target, direction, bypass_extensions=True)
        if direction == "response":
            schema["properties"]["owner"] = {
                "oneOf": [auto_schema.resolve_serializer(UserBasicSerializer, direction).ref, {"type": "null"}],
                "readOnly": True,
                "description": "The user responsible for the event, or null when it has no owner.",
            }
        return schema


class DefinitionListSerializer(serializers.ListSerializer):
    """Loads the users a page of definitions names in one query, before serializing the page."""

    def to_representation(self, data: Any) -> list[Any]:
        definitions = list(data)
        attach_metadata_users(definitions)
        return super().to_representation(definitions)


class DefinitionMetadataFieldsSerializer(serializers.Serializer):
    """The metadata fields both definition serializers show, which the definition carries as attributes.

    The serializers read the definition and its metadata as attributes rather than as a model, and show
    their fields in the order of `Meta.fields`.
    """

    class Meta:
        fields: tuple[str, ...] = ()

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        return {name: fields[name] for name in self.Meta.fields}

    description = serializers.CharField(
        allow_blank=True, allow_null=True, required=False, style={"base_template": "textarea.html"}
    )
    # Null for a definition whose metadata nobody edited
    updated_at = serializers.DateTimeField(read_only=True, allow_null=True)
    updated_by = UserBasicSerializer(read_only=True)
    verified = serializers.BooleanField(required=False)
    verified_at = serializers.DateTimeField(read_only=True, allow_null=True)
    verified_by = UserBasicSerializer(read_only=True)
    hidden = serializers.BooleanField(allow_null=True, required=False)


class EnterpriseEventDefinitionSerializer(
    QueryUsageFieldMixin, TaggedItemSerializerMixin, DefinitionMetadataFieldsSerializer
):
    id = serializers.UUIDField(read_only=True)
    # Set on create only, see get_fields
    name = serializers.CharField(max_length=400)
    created_at = serializers.DateTimeField(allow_null=True, read_only=True)
    last_seen_at = serializers.DateTimeField(allow_null=True, read_only=True)
    scheduled_deletion_at = serializers.DateTimeField(allow_null=True, read_only=True)
    enforcement_mode = serializers.ChoiceField(choices=SchemaEnforcementMode.choices, required=False)
    owner = serializers.IntegerField(
        allow_null=True,
        required=False,
        write_only=True,
        help_text="ID of the user responsible for the event. Null removes the owner.",
    )
    created_by = UserBasicSerializer(read_only=True)
    is_action = serializers.SerializerMethodField(read_only=True)
    action_id = serializers.IntegerField(read_only=True)
    is_calculating = serializers.BooleanField(read_only=True)
    last_calculated_at = serializers.DateTimeField(read_only=True)
    last_updated_at = serializers.DateTimeField(read_only=True)
    post_to_slack = serializers.BooleanField(default=False)
    default_columns = serializers.ListField(child=serializers.CharField(), required=False)
    media_preview_urls = serializers.SerializerMethodField(read_only=True)
    primary_property = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=False,
        max_length=400,
        help_text=(
            "Name of a single property on this event that PostHog UIs should display alongside the event "
            "(for example `$pathname` on `$pageview`). When set, surfaces like the session replay inspector "
            "show the property's value next to the event name without the user having to open the event."
        ),
    )

    class Meta:
        list_serializer_class = DefinitionListSerializer
        fields = (
            "id",
            "name",
            "owner",
            "description",
            "tags",
            "created_at",
            "updated_at",
            "updated_by",
            "last_seen_at",
            "last_updated_at",
            "verified",
            "verified_at",
            "verified_by",
            "hidden",
            "scheduled_deletion_at",
            "enforcement_mode",
            "primary_property",
            # Action fields
            "is_action",
            "action_id",
            "is_calculating",
            "last_calculated_at",
            "created_by",
            "post_to_slack",
            "default_columns",
            "media_preview_urls",
            "query_usage",
        )

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        if self.instance is not None:
            fields["name"] = serializers.CharField(read_only=True)
        return fields

    def validate_owner(self, value: int | None) -> User | None:
        if value is None:
            return None
        view = self.context.get("view")
        organization_id = getattr(view, "organization_id", None) if view else None
        if organization_id is None:
            raise serializers.ValidationError("Cannot assign owner without organization context")
        membership = (
            OrganizationMembership.objects.filter(organization_id=organization_id, user_id=value)
            .select_related("user")
            .first()
        )
        if membership is None:
            raise serializers.ValidationError("Owner must be a member of this organization")
        return membership.user

    def validate_name(self, value):
        # For creation, check if event definition with this name already exists
        if self.instance:
            return value

        view = self.context.get("view")
        if not view:
            return value

        if EventDefinition.objects.filter(team_id=view.team_id, name=value).exists():
            raise serializers.ValidationError(f"Event definition with name '{value}' already exists")

        return value

    def validate(self, data):
        validated_data = super().validate(data)

        # Validate mutual exclusion
        if "hidden" in validated_data and "verified" in validated_data:
            if validated_data["hidden"] and validated_data["verified"]:
                raise serializers.ValidationError("An event cannot be both hidden and verified")

        if validated_data.get("enforcement_mode") == "reject":
            request = self.context.get("request")
            if not request or not request.user:
                raise serializers.ValidationError(
                    'Setting schema enforcement mode to "reject" requires an authenticated request'
                )
            user = request.user
            org = getattr(user, "organization", None)
            org_id = str(org.id) if org else ""
            flag_enabled = posthoganalytics.feature_enabled(
                "schema-enforcement-reject",
                str(user.distinct_id),
                groups={"organization": org_id},
                group_properties={"organization": {"id": org_id}},
                only_evaluate_locally=False,
            )
            if not flag_enabled:
                raise serializers.ValidationError(
                    'Setting schema enforcement mode to "reject" requires the schema-enforcement-reject feature flag'
                )

        # Set verified metadata when verifying
        if "verified" in validated_data:
            user = self.context["request"].user
            if validated_data["verified"]:
                # Setting verified=True - only update metadata if not already verified (for updates)
                if self.instance is None or not self.instance.verified:
                    validated_data["verified_by"] = user
                    validated_data["verified_at"] = timezone.now()
                validated_data["hidden"] = False
            else:
                # Setting verified=False (unverifying)
                validated_data["verified_by"] = None
                validated_data["verified_at"] = None

        # Clear verified metadata when hiding
        if validated_data.get("hidden", False):
            validated_data["verified"] = False
            validated_data["verified_by"] = None
            validated_data["verified_at"] = None

        # Unhiding (directly or by verifying) cancels a scheduled delete, even if the event is hidden again later
        if validated_data.get("hidden") is False:
            validated_data["scheduled_deletion_at"] = None

        # Remove post_to_slack field - it exists on Action model but not EventDefinition
        validated_data.pop("post_to_slack", None)

        return validated_data

    def update(self, event_definition: EventDefinition, validated_data: dict[str, Any]) -> EventDefinition:
        """Write the metadata and any definition fields, and track a verification toggle.

        The instance carries the definition and its metadata for the response.
        """
        user = self.context["request"].user
        validated_data.pop("tags", None)
        updated_by = validated_data.pop("updated_by", user)
        change = split_definition_update(validated_data)
        written = update_definition_metadata(
            "event",
            [event_definition.id],
            lambda _current: change,
            updated_by_id=updated_by.pk if updated_by else None,
            update_definitions=bool(change.definition),
        )
        if not written:
            raise exceptions.NotFound("Event definition not found.")
        before, after = written[0].before, written[0].after

        if "verified" in validated_data and before.verified != after.verified:
            posthoganalytics.capture(
                "event verification toggled",
                distinct_id=str(user.distinct_id),
                properties={
                    "verified": after.verified,
                    "event_name": event_definition.name,
                    "is_custom_event": not event_definition.name.startswith("$"),
                },
                groups=groups(user.organization),
            )

        for name, value in change.definition.items():
            setattr(event_definition, name, value)
        with_metadata("event", event_definition, after)
        self._attempt_set_tags(self.initial_data.get("tags"), event_definition)
        return event_definition

    def create(self, validated_data: dict[str, Any]) -> EventDefinition:
        validated_data.pop("tags", None)
        user = self.context["request"].user
        updated_by = validated_data.pop("updated_by", user)
        change = split_definition_update(validated_data)
        # One transaction, so a failed metadata write leaves no definition behind for a retry to collide with
        with transaction.atomic():
            event_definition = EventDefinition.objects.create(**change.definition)
            written = update_definition_metadata(
                "event",
                [event_definition.id],
                lambda _current: DefinitionMetadataChange(metadata=change.metadata),
                updated_by_id=updated_by.pk if updated_by else None,
            )
        instance = with_metadata("event", event_definition, written[0].after)
        self._attempt_set_tags(self.initial_data.get("tags"), instance)
        return instance

    def to_representation(self, instance):
        representation = super().to_representation(instance)
        representation["owner"] = (
            UserBasicSerializer(instance=instance.owner).data if hasattr(instance, "owner") and instance.owner else None
        )

        # Ensure default_columns is always an array
        if representation.get("default_columns") is None:
            representation["default_columns"] = []

        return representation

    def get_is_action(self, obj) -> bool:
        return hasattr(obj, "action_id") and obj.action_id is not None

    def get_media_preview_urls(self, obj) -> list[str]:
        media_map = self.context.get("media_preview_urls_map")
        if media_map is not None:
            return media_map.get(str(obj.id), [])

        if not obj.id:
            return []
        previews = with_preview_media(ObjectMediaPreview.objects.filter(event_definition_id=obj.id)).order_by(
            "-updated_at"
        )
        return [p.media_url for p in visible_previews(previews, self.context.get("view")) if p.media_url]
