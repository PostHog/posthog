from posthog.test.base import APIBaseTest

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.api.schema_property_group import (
    MAX_GROUP_DESCRIPTION_LENGTH,
    MAX_PROPERTIES_PER_GROUP,
    MAX_PROPERTY_DESCRIPTION_LENGTH,
    SchemaPropertyGroupSerializer,
)
from posthog.models import Project

from products.event_definitions.backend.models import (
    EventDefinition,
    EventSchema,
    SchemaPropertyGroup,
    SchemaPropertyGroupProperty,
)


class TestSchemaPropertyGroupAPI(APIBaseTest):
    @parameterized.expand([("String",), ("Object",), ("Array",)])
    def test_create_property_group_with_properties(self, property_type: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.project.id}/schema_property_groups/",
            {
                "name": "User Info",
                "description": "Basic user information",
                "properties": [
                    {
                        "name": "user_id",
                        "property_type": property_type,
                        "is_required": True,
                        "description": "User ID",
                    },
                    {
                        "name": "email",
                        "property_type": "String",
                        "is_required": False,
                        "description": "Email",
                    },
                ],
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["name"] == "User Info"
        assert data["description"] == "Basic user information"
        assert len(data["properties"]) == 2
        assert data["properties"][0]["name"] == "email"
        assert data["properties"][0]["is_required"] is False
        assert data["properties"][1]["name"] == "user_id"
        assert data["properties"][1]["is_required"] is True
        assert data["properties"][1]["property_type"] == property_type

    @parameterized.expand(
        [
            ("typescript", "any[]"),
            ("python", "List[Any]"),
            ("golang", "[]interface{}"),
        ]
    )
    def test_array_property_generates_array_type(self, language: str, expected_type: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.project.id}/schema_property_groups/",
            {
                "name": "Basket",
                "properties": [{"name": "items", "property_type": "Array", "is_required": True}],
            },
        )
        assert response.status_code == status.HTTP_201_CREATED
        event = EventDefinition.objects.create(team=self.team, project=self.project, name="basket_saved")
        EventSchema.objects.create(event_definition=event, property_group_id=response.json()["id"])

        response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/{language}/")

        assert response.status_code == status.HTTP_200_OK
        assert expected_type in response.json()["content"]

    def test_create_property_group_with_is_optional_in_types(self):
        response = self.client.post(
            f"/api/projects/{self.project.id}/schema_property_groups/",
            {
                "name": "Super Props Group",
                "properties": [
                    {
                        "name": "team_id",
                        "property_type": "String",
                        "is_required": True,
                        "is_optional_in_types": True,
                        "description": "Set via super properties",
                    },
                    {
                        "name": "user_id",
                        "property_type": "String",
                        "is_required": True,
                        "is_optional_in_types": False,
                    },
                ],
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        team_id_prop = next(p for p in data["properties"] if p["name"] == "team_id")
        user_id_prop = next(p for p in data["properties"] if p["name"] == "user_id")
        assert team_id_prop["is_optional_in_types"] is True
        assert team_id_prop["is_required"] is True
        assert user_id_prop["is_optional_in_types"] is False

    def test_update_property_group_preserves_existing_properties(self):
        # Create initial property group
        property_group = SchemaPropertyGroup.objects.create(
            team=self.team, project=self.project, name="Test Group", description="Test"
        )
        prop1 = SchemaPropertyGroupProperty.objects.create(
            property_group=property_group, name="prop1", property_type="String"
        )
        prop2 = SchemaPropertyGroupProperty.objects.create(
            property_group=property_group, name="prop2", property_type="Numeric"
        )

        # Update: keep prop1, modify prop2, add prop3, delete nothing
        response = self.client.patch(
            f"/api/projects/{self.project.id}/schema_property_groups/{property_group.id}/",
            {
                "properties": [
                    {"id": str(prop1.id), "name": "prop1", "property_type": "String"},
                    {"id": str(prop2.id), "name": "prop2_updated", "property_type": "Numeric"},
                    {"name": "prop3", "property_type": "Boolean"},
                ]
            },
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["properties"]) == 3

        # Properties are recreated with new IDs, check by name and values
        prop_names = {p["name"] for p in data["properties"]}
        assert "prop1" in prop_names
        assert "prop2_updated" in prop_names
        assert "prop3" in prop_names

        # Verify types are correct
        prop2_updated = next(p for p in data["properties"] if p["name"] == "prop2_updated")
        assert prop2_updated["property_type"] == "Numeric"
        prop3 = next(p for p in data["properties"] if p["name"] == "prop3")
        assert prop3["property_type"] == "Boolean"

    def test_update_property_group_deletes_removed_properties(self):
        # Create property group with 2 properties
        property_group = SchemaPropertyGroup.objects.create(team=self.team, project=self.project, name="Test Group")
        prop1 = SchemaPropertyGroupProperty.objects.create(
            property_group=property_group, name="prop1", property_type="String"
        )
        SchemaPropertyGroupProperty.objects.create(property_group=property_group, name="prop2", property_type="Numeric")

        # Update to only keep prop1
        response = self.client.patch(
            f"/api/projects/{self.project.id}/schema_property_groups/{property_group.id}/",
            {
                "properties": [
                    {"id": str(prop1.id), "name": "prop1", "property_type": "String"},
                ]
            },
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["properties"]) == 1
        assert data["properties"][0]["name"] == "prop1"

    def test_unique_constraint_on_team_and_name(self):
        SchemaPropertyGroup.objects.create(team=self.team, project=self.project, name="Duplicate Name")

        response = self.client.post(
            f"/api/projects/{self.project.id}/schema_property_groups/",
            {"name": "Duplicate Name", "description": "Should fail"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists" in str(response.json())

    def test_property_name_accepts_nonstandard_names(self):
        """Non-standard property names (e.g., starting with numbers, containing spaces) should be accepted
        to support grandfathered property names that are already in use."""
        max_length_name = "a" * 200
        response = self.client.post(
            f"/api/projects/{self.project.id}/schema_property_groups/",
            {
                "name": "Test Group",
                "properties": [
                    {"name": "123startswithnumber", "property_type": "String"},
                    {"name": "has spaces", "property_type": "String"},
                    {"name": "has-dashes", "property_type": "String"},
                    {"name": "$special_prefix", "property_type": "String"},
                    {"name": max_length_name, "property_type": "String"},
                ],
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        property_names = {p["name"] for p in data["properties"]}
        assert "123startswithnumber" in property_names
        assert "has spaces" in property_names
        assert "has-dashes" in property_names
        assert "$special_prefix" in property_names
        assert max_length_name in property_names

    def test_property_name_rejects_empty(self):
        """Empty property names should be rejected."""
        response = self.client.post(
            f"/api/projects/{self.project.id}/schema_property_groups/",
            {
                "name": "Test Group",
                "properties": [
                    {"name": "", "property_type": "String"},
                ],
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        response_str = str(response.json()).lower()
        assert "blank" in response_str or "required" in response_str

    def test_property_name_rejects_too_long(self):
        """Property names over 200 characters should be rejected."""
        long_name = "a" * 201
        response = self.client.post(
            f"/api/projects/{self.project.id}/schema_property_groups/",
            {
                "name": "Test Group",
                "properties": [
                    {"name": long_name, "property_type": "String"},
                ],
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "200 characters or less" in str(response.json())

    def test_create_rejects_too_many_properties_without_writing(self):
        response = self.client.post(
            f"/api/projects/{self.project.id}/schema_property_groups/",
            {
                "name": "Too big",
                "properties": [
                    {"name": f"p{i}", "property_type": "String"} for i in range(MAX_PROPERTIES_PER_GROUP + 1)
                ],
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "properties__non_field_errors"
        assert not SchemaPropertyGroup.objects.filter(team=self.team, name="Too big").exists()

    def test_delete_property_group(self):
        property_group = SchemaPropertyGroup.objects.create(team=self.team, project=self.project, name="To Delete")
        SchemaPropertyGroupProperty.objects.create(property_group=property_group, name="prop1", property_type="String")

        response = self.client.delete(f"/api/projects/{self.project.id}/schema_property_groups/{property_group.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not SchemaPropertyGroup.objects.filter(id=property_group.id).exists()
        # Properties should be cascade deleted
        assert not SchemaPropertyGroupProperty.objects.filter(property_group=property_group).exists()

    def test_list_includes_events(self):
        # Create property group
        property_group = SchemaPropertyGroup.objects.create(team=self.team, project=self.project, name="Test Group")

        # Create event and associate it
        event_def = EventDefinition.objects.create(team=self.team, project=self.project, name="test_event")
        EventSchema.objects.create(event_definition=event_def, property_group=property_group)

        response = self.client.get(f"/api/projects/{self.project.id}/schema_property_groups/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        property_groups = data["results"] if "results" in data else data

        test_group = next((pg for pg in property_groups if pg["id"] == str(property_group.id)), None)
        assert test_group is not None
        assert "events" in test_group
        assert len(test_group["events"]) == 1
        assert test_group["events"][0]["name"] == "test_event"


class TestEventSchemaAPI(APIBaseTest):
    def test_create_event_schema(self):
        property_group = SchemaPropertyGroup.objects.create(team=self.team, project=self.project, name="Test Group")
        event_def = EventDefinition.objects.create(team=self.team, project=self.project, name="test_event")

        response = self.client.post(
            f"/api/projects/{self.project.id}/event_schemas/",
            {
                "event_definition": event_def.id,
                "property_group_id": str(property_group.id),
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["property_group"]["id"] == str(property_group.id)

    def test_prevent_duplicate_event_schema(self):
        property_group = SchemaPropertyGroup.objects.create(team=self.team, project=self.project, name="Test Group")
        event_def = EventDefinition.objects.create(team=self.team, project=self.project, name="test_event")

        # Create first event schema
        EventSchema.objects.create(event_definition=event_def, property_group=property_group)

        # Try to create duplicate
        response = self.client.post(
            f"/api/projects/{self.project.id}/event_schemas/",
            {
                "event_definition": event_def.id,
                "property_group_id": str(property_group.id),
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Check that it's a uniqueness error
        response_data = response.json()
        assert "unique" in str(response_data).lower()

    def test_delete_event_schema(self):
        property_group = SchemaPropertyGroup.objects.create(team=self.team, project=self.project, name="Test Group")
        event_def = EventDefinition.objects.create(team=self.team, project=self.project, name="test_event")
        event_schema = EventSchema.objects.create(event_definition=event_def, property_group=property_group)

        response = self.client.delete(f"/api/projects/{self.project.id}/event_schemas/{event_schema.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not EventSchema.objects.filter(id=event_schema.id).exists()

    def test_cross_team_property_group_rejection(self):
        other_project, other_team = Project.objects.create_with_team(
            organization=self.organization,
            name="Other Project",
            initiating_user=self.user,
            team_fields={"name": "Other Team"},
        )
        other_property_group = SchemaPropertyGroup.objects.create(
            team=other_team, project=other_project, name="Other Team Group"
        )
        event_def = EventDefinition.objects.create(team=self.team, project=self.project, name="test_event")

        response = self.client.post(
            f"/api/projects/{self.project.id}/event_schemas/",
            {"event_definition": event_def.id, "property_group_id": str(other_property_group.id)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "does not exist" in str(response.json())

    def test_cross_team_event_definition_rejection(self):
        other_project, other_team = Project.objects.create_with_team(
            organization=self.organization,
            name="Other Project",
            initiating_user=self.user,
            team_fields={"name": "Other Team"},
        )
        other_event_def = EventDefinition.objects.create(
            team=other_team, project=other_project, name="other_team_event"
        )
        property_group = SchemaPropertyGroup.objects.create(team=self.team, project=self.project, name="Test Group")

        response = self.client.post(
            f"/api/projects/{self.project.id}/event_schemas/",
            {"event_definition": other_event_def.id, "property_group_id": str(property_group.id)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "does not exist" in str(response.json())


def _properties(count: int, description: str = "") -> list[dict]:
    return [{"name": f"p{i}", "property_type": "String", "description": description} for i in range(count)]


class TestSchemaPropertyGroupSerializerLimits(SimpleTestCase):
    def test_accepts_payload_at_every_limit(self) -> None:
        serializer = SchemaPropertyGroupSerializer(
            data={
                "name": "At the limits",
                "description": "d" * MAX_GROUP_DESCRIPTION_LENGTH,
                "properties": _properties(MAX_PROPERTIES_PER_GROUP, "d" * MAX_PROPERTY_DESCRIPTION_LENGTH),
            }
        )

        assert serializer.is_valid(), serializer.errors

    @parameterized.expand(
        [
            (
                "too_many_properties",
                {"properties": _properties(MAX_PROPERTIES_PER_GROUP + 1)},
                lambda errors: errors["properties"]["non_field_errors"][0],
                f"A property group can have up to {MAX_PROPERTIES_PER_GROUP:,} properties. Split them across more than one group.",
            ),
            (
                "group_description_too_long",
                {"description": "d" * (MAX_GROUP_DESCRIPTION_LENGTH + 1)},
                lambda errors: errors["description"][0],
                f"Description must be {MAX_GROUP_DESCRIPTION_LENGTH:,} characters or less",
            ),
            (
                "property_description_too_long",
                {"properties": _properties(1, "d" * (MAX_PROPERTY_DESCRIPTION_LENGTH + 1))},
                lambda errors: errors["properties"][0]["description"][0],
                f"Property description must be {MAX_PROPERTY_DESCRIPTION_LENGTH:,} characters or less",
            ),
        ]
    )
    def test_rejects_payload_over_limit(self, _name: str, overrides: dict, error_at, expected_message: str) -> None:
        serializer = SchemaPropertyGroupSerializer(data={"name": "Over the limit", **overrides})

        assert not serializer.is_valid()
        error = error_at(serializer.errors)
        assert error.code == "max_length"
        assert str(error) == expected_message
