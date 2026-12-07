import logging

from django.db import IntegrityError, transaction

from drf_spectacular.utils import extend_schema_field
from rest_framework import mixins, serializers, viewsets
from rest_framework.permissions import SAFE_METHODS
from rest_framework.request import Request

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.permissions import is_scout_sandbox_request
from posthog.taxonomy.scout_writes import refuse_scout_taxonomy_write

from products.event_definitions.backend.models import SchemaPropertyGroup, SchemaPropertyGroupProperty

MAX_PROPERTY_NAME_LENGTH = 200
MAX_PROPERTIES_PER_GROUP = 1_000
MAX_GROUP_DESCRIPTION_LENGTH = 10_000
MAX_PROPERTY_DESCRIPTION_LENGTH = 2_000


class SchemaPropertyGroupPropertySerializer(serializers.ModelSerializer):
    class Meta:
        model = SchemaPropertyGroupProperty
        fields = (
            "id",
            "name",
            "property_type",
            "is_required",
            "is_optional_in_types",
            "description",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")
        extra_kwargs = {
            "id": {"help_text": "Unique identifier of the property."},
            "name": {
                "help_text": f"Event property name, such as `$browser` or `plan`. At most {MAX_PROPERTY_NAME_LENGTH} characters, and unique within the group."
            },
            "property_type": {"help_text": "Expected type of the property value."},
            "is_required": {"help_text": "Whether every event using this group must send the property."},
            "is_optional_in_types": {
                "help_text": "Whether generated TypeScript, Python and Go types mark the property as optional, even when it is required."
            },
            "description": {
                "max_length": MAX_PROPERTY_DESCRIPTION_LENGTH,
                "error_messages": {
                    "max_length": f"Property description must be {MAX_PROPERTY_DESCRIPTION_LENGTH:,} characters or less"
                },
                "help_text": f"What the property means. At most {MAX_PROPERTY_DESCRIPTION_LENGTH:,} characters.",
            },
            "created_at": {"help_text": "When the property was added to the group."},
            "updated_at": {"help_text": "When the property was last changed."},
        }

    def validate_name(self, value: str) -> str:
        if not value or not value.strip():
            raise serializers.ValidationError("Property name is required")

        cleaned_value = value.strip()
        if len(cleaned_value) > MAX_PROPERTY_NAME_LENGTH:
            raise serializers.ValidationError(f"Property name must be {MAX_PROPERTY_NAME_LENGTH} characters or less")

        return cleaned_value


class EventDefinitionBasicSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Unique identifier of the event definition.")
    name = serializers.CharField(help_text="Event name.")


class SchemaPropertyGroupSerializer(serializers.ModelSerializer):
    # DRF checks max_length before it validates the items, and create() and update() write one row per item,
    # so a list over the limit is refused before any per-item work or database write.
    properties: serializers.ListSerializer[SchemaPropertyGroupProperty] = serializers.ListSerializer(
        child=SchemaPropertyGroupPropertySerializer(),
        required=False,
        max_length=MAX_PROPERTIES_PER_GROUP,
        error_messages={
            "max_length": f"A property group can have up to {MAX_PROPERTIES_PER_GROUP:,} properties. Split them across more than one group."
        },
        help_text=f"Properties in the group. On update, the list replaces the group's properties. At most {MAX_PROPERTIES_PER_GROUP:,} properties.",
    )
    created_by = UserBasicSerializer(read_only=True, help_text="User who created the group.")
    events = serializers.SerializerMethodField(help_text="Events that use this property group, sorted by name.")

    class Meta:
        model = SchemaPropertyGroup
        fields = (
            "id",
            "name",
            "description",
            "properties",
            "events",
            "created_at",
            "updated_at",
            "created_by",
        )
        read_only_fields = ("id", "created_at", "updated_at", "created_by")
        extra_kwargs = {
            "id": {"help_text": "Unique identifier of the property group."},
            "name": {"help_text": "Name of the property group, unique within the project."},
            "description": {
                "max_length": MAX_GROUP_DESCRIPTION_LENGTH,
                "error_messages": {
                    "max_length": f"Description must be {MAX_GROUP_DESCRIPTION_LENGTH:,} characters or less"
                },
                "help_text": f"What the property group represents. At most {MAX_GROUP_DESCRIPTION_LENGTH:,} characters.",
            },
            "created_at": {"help_text": "When the property group was created."},
            "updated_at": {"help_text": "When the property group was last changed."},
        }

    @extend_schema_field(EventDefinitionBasicSerializer(many=True))
    def get_events(self, obj):
        event_schemas = obj.event_schemas.select_related("event_definition").all()
        event_definitions = sorted([es.event_definition for es in event_schemas], key=lambda e: e.name.lower())
        return EventDefinitionBasicSerializer(event_definitions, many=True).data

    def create(self, validated_data):
        properties_data = validated_data.pop("properties", [])
        request = self.context.get("request")

        try:
            property_group = SchemaPropertyGroup.objects.create(
                **validated_data,
                team_id=self.context["team_id"],
                project_id=self.context["project_id"],
                created_by=request.user if request else None,
            )

            for property_data in properties_data:
                SchemaPropertyGroupProperty.objects.create(property_group=property_group, **property_data)

            return property_group
        except IntegrityError as e:
            if "unique_schema_property_group_team_name" in str(e):
                raise serializers.ValidationError(
                    {"name": "A property group with this name already exists for this team"}
                )
            logging.error(f"Database integrity error while creating property group: {e}", exc_info=True)
            raise serializers.ValidationError("Could not create property group due to a database error.")

    def update(self, instance, validated_data):
        properties_data = validated_data.pop("properties", None)

        try:
            with transaction.atomic():
                instance.name = validated_data.get("name", instance.name)
                instance.description = validated_data.get("description", instance.description)
                instance.save()

                if properties_data is not None:
                    existing_properties = {prop.id: prop for prop in instance.properties.all()}
                    incoming_property_ids = {prop.get("id") for prop in properties_data if prop.get("id")}

                    # Delete properties that are no longer present
                    properties_to_delete = set(existing_properties.keys()) - incoming_property_ids
                    if properties_to_delete:
                        SchemaPropertyGroupProperty.objects.filter(id__in=properties_to_delete).delete()

                    # Update existing properties and create new ones
                    for property_data in properties_data:
                        property_id = property_data.pop("id", None)
                        if property_id and property_id in existing_properties:
                            # Update existing property
                            existing_prop = existing_properties[property_id]
                            for key, value in property_data.items():
                                setattr(existing_prop, key, value)
                            existing_prop.save()
                        else:
                            # Create new property
                            SchemaPropertyGroupProperty.objects.create(property_group=instance, **property_data)

            # Query fresh instance with properties to ensure all data is current
            return SchemaPropertyGroup.objects.prefetch_related("properties").get(pk=instance.pk)
        except IntegrityError as e:
            error_str = str(e)

            # Handle duplicate property name within group
            if "unique_property_group_property_name" in error_str:
                # Extract the property name from the error message
                import re

                match = re.search(r"\(property_group_id, name\)=\([^,]+, ([^)]+)\)", error_str)
                if match:
                    property_name = match.group(1)
                    raise serializers.ValidationError(
                        {"properties": f"A property named '{property_name}' already exists in this group"}
                    )
                raise serializers.ValidationError(
                    {"properties": "A property with this name already exists in this group"}
                )

            # Handle duplicate property group name
            if "unique_schema_property_group_team_name" in error_str:
                raise serializers.ValidationError({"name": "A property group with this name already exists"})

            logging.error(f"Database integrity error while updating property group: {e}", exc_info=True)
            raise serializers.ValidationError("Could not update property group due to a database error.")


class SchemaPropertyGroupViewSet(
    TeamAndOrgViewSetMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "event_definition"
    serializer_class = SchemaPropertyGroupSerializer
    queryset = SchemaPropertyGroup.objects.all()
    lookup_field = "id"

    def check_permissions(self, request: Request) -> None:
        super().check_permissions(request)
        if request.method not in SAFE_METHODS:
            refuse_scout_taxonomy_write(is_scout_sandbox_request(request))

    def safely_get_queryset(self, queryset):
        return (
            queryset.filter(team_id=self.team_id)
            .prefetch_related("properties", "event_schemas__event_definition")
            .order_by("name")
        )
