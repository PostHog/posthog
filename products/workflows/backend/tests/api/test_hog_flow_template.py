import json
from pathlib import Path
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.models import Organization, Team, User

from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.cdp.backend.templates.fixtures import template_slack
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.workflows.backend import templates as templates_module
from products.workflows.backend.models.hog_flow.hog_flow_template import HogFlowTemplate
from products.workflows.backend.templates import TEMPLATE_FILES, clear_template_cache, load_global_templates

webhook_template = MOCK_NODE_TEMPLATES[0]


class TestHogFlowTemplateAPI(APIBaseTest):
    def setUp(self):
        super().setUp()

        # Create slack template in DB
        sync_template_to_db(template_slack)
        sync_template_to_db(webhook_template)

        # Create a template with default inputs for testing
        self.template_with_defaults = HogFunctionTemplate.objects.create(
            template_id="template-test-defaults",
            sha="1.0.0",
            name="Test Template With Defaults",
            description="Template with default inputs",
            code="return event",
            code_language="hog",
            inputs_schema=[
                {
                    "key": "url",
                    "type": "string",
                    "label": "URL",
                    "required": True,
                    "default": "https://default.example.com",
                },
                {
                    "key": "method",
                    "type": "string",
                    "label": "Method",
                    "required": False,
                    "default": "POST",
                },
                {
                    "key": "headers",
                    "type": "json",
                    "label": "Headers",
                    "required": False,
                    "default": {"Content-Type": "application/json"},
                },
                {
                    "key": "api_key",
                    "type": "string",
                    "label": "API key",
                    "required": False,
                    "secret": True,
                },
            ],
            type="destination",
            status="stable",
            category=["Testing"],
            free=True,
        )

    def _create_hog_flow_data(self, include_metadata: bool = False, custom_inputs: Any = None) -> dict[str, Any]:
        """Helper to create hog flow data for template creation"""
        trigger_action = {
            "id": "trigger_node",
            "name": "trigger_1",
            "type": "trigger",
            "config": {
                "type": "event",
                "filters": {
                    "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                },
            },
        }

        function_action = {
            "id": "action_1",
            "name": "action_1",
            "type": "function",
            "config": {
                "template_id": "template-test-defaults",
                "inputs": custom_inputs
                if custom_inputs is not None
                else {
                    "url": {"value": "https://custom.example.com"},
                    "method": {"value": "GET"},
                },
            },
        }

        hog_flow_data: dict[str, Any] = {
            "name": "Test Template Flow",
            "description": "Test description",
            "actions": [trigger_action, function_action],
            "scope": "team",
        }

        if include_metadata:
            hog_flow_data.update(
                {
                    "id": "should-be-removed-id",
                    "team_id": 99999,
                    "created_at": "2024-01-01T00:00:00Z",
                    "updated_at": "2024-01-02T00:00:00Z",
                    "status": "active",
                }
            )

        return hog_flow_data

    def test_template_creation(self):
        """Test that templates are created with correct function actions"""
        hog_flow_data = self._create_hog_flow_data(custom_inputs={"url": {"value": "https://custom.example.com"}})

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201, response.json()

        template = HogFlowTemplate.objects.get(pk=response.json()["id"])
        function_action = next(action for action in template.actions if action["type"] == "function")

        # Verify inputs are preserved - only url was provided in custom_inputs
        assert function_action["config"]["inputs"] == {"url": {"value": "https://custom.example.com"}}

    @parameterized.expand(
        [
            ("flat_list", [{"key": "plan", "value": "pro", "operator": "exact", "type": "person"}]),
            (
                "filter_groups",
                {
                    "type": "OR",
                    "values": [
                        {
                            "type": "AND",
                            "values": [{"key": "plan", "value": "pro", "operator": "exact", "type": "person"}],
                        },
                        {
                            "type": "AND",
                            "values": [{"key": "plan", "value": "enterprise", "operator": "exact", "type": "person"}],
                        },
                    ],
                },
            ),
        ]
    )
    def test_template_creation_keeps_a_branch_condition(self, _name: str, properties: list | dict) -> None:
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["actions"].append(
            {
                "id": "branch",
                "name": "Branch",
                "type": "conditional_branch",
                "config": {"conditions": [{"filters": {"properties": properties}}]},
            }
        )

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data, format="json")

        assert response.status_code == 201, response.json()
        template = HogFlowTemplate.objects.get(pk=response.json()["id"])
        branch = next(action for action in template.actions if action["type"] == "conditional_branch")
        assert branch["config"]["conditions"][0]["filters"]["properties"] == properties

    def _template_with_secret_inputs(self, secret: str) -> dict[str, Any]:
        inputs = {"url": {"value": "https://custom.example.com"}, "api_key": {"value": secret}}
        hog_flow_data = self._create_hog_flow_data(custom_inputs=inputs)
        hog_flow_data["actions"][0]["config"] = {
            "type": "webhook",
            "template_id": "template-test-defaults",
            "inputs": inputs,
        }
        return hog_flow_data

    def test_template_never_stores_secret_inputs(self):
        create = self.client.post(
            f"/api/projects/{self.team.id}/hog_flow_templates",
            self._template_with_secret_inputs("CREATE-SECRET"),
            format="json",
        )
        assert create.status_code == 201, create.json()
        template_id = create.json()["id"]

        update = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}",
            self._template_with_secret_inputs("UPDATE-SECRET"),
            format="json",
        )
        assert update.status_code == 200, update.json()

        stored = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}").json()
        for body in (create.json(), update.json(), stored):
            for action in body["actions"]:
                assert action["config"]["inputs"] == {"url": {"value": "https://custom.example.com"}}
            assert body["trigger"]["inputs"] == {"url": {"value": "https://custom.example.com"}}

    def _template_stored_with_secrets(self) -> HogFlowTemplate:
        stored = self._template_with_secret_inputs("STORED-SECRET")
        return HogFlowTemplate.objects.create(
            team=self.team,
            name=stored["name"],
            scope="team",
            actions=stored["actions"],
            trigger=stored["actions"][0]["config"],
        )

    def test_reading_a_template_stored_with_secrets_drops_them(self):
        template = self._template_stored_with_secrets()

        retrieved = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates/{template.id}").json()
        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates").json()

        assert "STORED-SECRET" not in json.dumps([retrieved, listed])
        assert retrieved["actions"][1]["config"]["inputs"] == {"url": {"value": "https://custom.example.com"}}

    def test_scope_only_update_drops_secret_inputs_stored_before(self):
        template = self._template_stored_with_secrets()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flow_templates/{template.id}",
            {"scope": "organization"},
            format="json",
        )

        assert response.status_code == 200, response.json()
        template.refresh_from_db()
        assert template.scope == "organization"
        assert "STORED-SECRET" not in json.dumps([template.actions, template.trigger])

    def test_template_creation_with_multiple_function_actions(self):
        """Test that all function actions preserve their inputs when creating templates"""
        trigger_action = {
            "id": "trigger_node",
            "name": "trigger_1",
            "type": "trigger",
            "config": {
                "type": "event",
                "filters": {
                    "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                },
            },
        }

        function_action_1 = {
            "id": "action_1",
            "name": "action_1",
            "type": "function",
            "config": {
                "template_id": "template-test-defaults",
                "inputs": {"url": {"value": "https://custom1.example.com"}},
            },
        }

        function_action_2 = {
            "id": "action_2",
            "name": "action_2",
            "type": "function",
            "config": {
                "template_id": "template-test-defaults",
                "inputs": {"url": {"value": "https://custom2.example.com"}},
            },
        }

        hog_flow_data = {
            "name": "Test Template Flow",
            "actions": [trigger_action, function_action_1, function_action_2],
            "scope": "team",
        }

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201, response.json()

        template = HogFlowTemplate.objects.get(pk=response.json()["id"])

        function_actions = [action for action in template.actions if action["type"] == "function"]
        assert len(function_actions) == 2

        assert function_actions[0]["config"]["inputs"] == {"url": {"value": "https://custom1.example.com"}}
        assert function_actions[1]["config"]["inputs"] == {"url": {"value": "https://custom2.example.com"}}

    @parameterized.expand(
        [
            ("schedule", {"type": "schedule"}, 201),
            ("cohort", {"type": "cohort", "cohort_id": 1, "transition": "entered"}, 201),
            (
                "slack_message",
                {
                    "type": "internal-event",
                    "filters": {
                        "source": "internal-events",
                        "events": [{"id": "$slack_message_received", "type": "events"}],
                        "properties": [{"key": "bot_id", "operator": "is_set", "type": "event"}],
                    },
                },
                201,
            ),
            (
                "support_reply",
                {
                    "type": "internal-event",
                    "filters": {
                        "source": "internal-events",
                        "events": [{"id": "$conversation_message_sent", "type": "events"}],
                        "properties": [
                            {"key": "customer_email_verified", "value": ["true"], "operator": "exact", "type": "event"}
                        ],
                    },
                },
                201,
            ),
            (
                "disallowed_internal_event",
                {
                    "type": "internal-event",
                    "filters": {"source": "internal-events", "events": [{"id": "$billing_event", "type": "events"}]},
                },
                400,
            ),
        ]
    )
    def test_template_creation_trigger_types(self, _name: str, trigger_config: dict, expected_status: int) -> None:
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["actions"][0]["config"] = trigger_config

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data, format="json")

        assert response.status_code == expected_status, response.json()

    def test_template_creation_sets_team_and_created_by(self):
        """Test that team_id and created_by are set from context"""
        hog_flow_data = self._create_hog_flow_data()

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201, response.json()

        template = HogFlowTemplate.objects.get(pk=response.json()["id"])

        assert template.team_id == self.team.id
        assert template.created_by == self.user

    @parameterized.expand(
        [
            ("missing_template", "function", "missing", "actions__1__template_id", "Template not found"),
            # A trigger kind sent as a step type skipped both the template check and secret stripping.
            ("trigger_kind_as_step_type", "webhook", "template-test-defaults", "actions__1__type", "Unsupported"),
            (
                "sandbox_email_step",
                "email_sandbox",
                "template-test-defaults",
                "actions__1__type",
                "PostHog test sender",
            ),
            ("ab_test_step", "ab_test", "template-test-defaults", "actions__1__type", "A/B test step"),
        ]
    )
    def test_template_action_validation(
        self, _name: str, action_type: str, template_id: str, expected_attr: str, expected_detail: str
    ) -> None:
        hog_flow_data = self._create_hog_flow_data(custom_inputs={"api_key": {"value": "SECRET"}})
        hog_flow_data["actions"][1]["type"] = action_type
        hog_flow_data["actions"][1]["config"]["template_id"] = template_id

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data, format="json")

        assert response.status_code == 400, response.json()
        assert response.json()["attr"] == expected_attr
        assert expected_detail in response.json()["detail"]
        assert not HogFlowTemplate.objects.exists()

    def test_template_scope_field(self):
        """Test that scope field can be set to team but not global (global templates are code-only)"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "team"
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201, response.json()

        template = HogFlowTemplate.objects.get(pk=response.json()["id"])
        assert template.scope == "team"

        # Even staff users cannot create global templates in the database
        self.user.is_staff = True
        self.user.save()
        hog_flow_data["scope"] = "global"
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 403
        assert "global workflow templates are stored in code" in response.json()["detail"].lower()

    def test_template_image_url_field(self):
        """Test that image_url field can be set"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["image_url"] = "https://example.com/image.png"

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201, response.json()

        template = HogFlowTemplate.objects.get(pk=response.json()["id"])
        assert template.image_url == "https://example.com/image.png"

    def test_template_tags_field(self):
        """Test that tags field can be set, updated, and defaults to empty list"""
        hog_flow_data = self._create_hog_flow_data()
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201, response.json()
        assert response.json()["tags"] == []
        template = HogFlowTemplate.objects.get(pk=response.json()["id"])
        assert template.tags == []

        hog_flow_data["tags"] = ["ingestion", "batch"]
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201, response.json()
        assert response.json()["tags"] == ["ingestion", "batch"]

        template = HogFlowTemplate.objects.get(pk=response.json()["id"])
        assert template.tags == ["ingestion", "batch"]

        template_id = response.json()["id"]
        update_data = self._create_hog_flow_data()
        update_data["tags"] = ["updated-tag"]
        response = self.client.patch(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}", update_data)
        assert response.status_code == 200
        assert response.json()["tags"] == ["updated-tag"]
        template.refresh_from_db()
        assert template.tags == ["updated-tag"]

    def test_template_filtering_returns_global_and_team_templates(self):
        """Test that listing templates returns file-based global templates and team templates from DB"""
        team_template_data = self._create_hog_flow_data()
        team_template_data["scope"] = "team"
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", team_template_data)
        assert response.status_code == 201
        team_template_id = response.json()["id"]

        # Load file-based global templates
        clear_template_cache()
        file_templates = load_global_templates()
        assert len(file_templates) > 0, "No global templates loaded from files"
        file_template_id = file_templates[0]["id"]

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_team_template = HogFlowTemplate.objects.create(
            name="Other Team Template",
            team=other_team,
            scope="team",
            trigger={"type": "event"},
            actions=[],
            created_by=self.user,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates")
        assert response.status_code == 200

        template_ids = [t["id"] for t in response.json()["results"]]

        # Should include team template and file-based global templates
        assert team_template_id in template_ids
        assert file_template_id in template_ids

        # Should not include other team's templates
        assert str(other_team_template.id) not in template_ids

    def test_template_filtering_global_templates_visible_to_all_teams(self):
        """Test that file-based global templates are visible to all teams"""
        clear_template_cache()
        file_templates = load_global_templates()
        assert len(file_templates) > 0, "No global templates loaded from files"
        global_template_id = file_templates[0]["id"]

        other_team = Team.objects.create(organization=self.organization, name="Other Team")

        response = self.client.get(f"/api/projects/{other_team.id}/hog_flow_templates")
        assert response.status_code == 200

        template_ids = [t["id"] for t in response.json()["results"]]
        assert global_template_id in template_ids

    @parameterized.expand([("step_available", [], True), ("step_gated", ["template-posthog-classify"], False)])
    def test_template_with_a_gated_step_is_served_only_when_the_team_has_the_step(
        self, _name: str, hidden_step_ids: list[str], expected_listed: bool
    ) -> None:
        clear_template_cache()
        gated_template_id = next(
            template["id"]
            for template in load_global_templates()
            if any(action["config"].get("template_id") == "template-posthog-classify" for action in template["actions"])
        )

        with patch(
            "products.workflows.backend.services.hog_flow_templates.hidden_gated_template_ids",
            return_value=hidden_step_ids,
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates?limit=200")

            retrieve_response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates/{gated_template_id}")

        assert response.status_code == 200
        template_ids = [t["id"] for t in response.json()["results"]]
        assert (gated_template_id in template_ids) is expected_listed
        assert retrieve_response.status_code == (200 if expected_listed else 404)

    def test_cannot_read_other_team_template(self):
        """Test that users cannot read team templates from other teams"""
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_team_template = HogFlowTemplate.objects.create(
            name="Other Team Template",
            team=other_team,
            scope="team",
            trigger={"type": "event"},
            actions=[],
            created_by=self.user,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates/{other_team_template.id}")
        assert response.status_code == 404

    def test_cannot_update_other_team_template(self):
        """Test that users cannot update team templates from other teams"""
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_team_template = HogFlowTemplate.objects.create(
            name="Other Team Template",
            team=other_team,
            scope="team",
            trigger={"type": "event"},
            actions=[],
            created_by=self.user,
        )

        update_data = self._create_hog_flow_data()
        update_data["name"] = "Updated Name"

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flow_templates/{other_team_template.id}", update_data
        )
        assert response.status_code == 404

    def test_cannot_delete_other_team_template(self):
        """Test that users cannot delete team templates from other teams"""
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_team_template = HogFlowTemplate.objects.create(
            name="Other Team Template",
            team=other_team,
            scope="team",
            trigger={"type": "event"},
            actions=[],
            created_by=self.user,
        )

        response = self.client.delete(f"/api/projects/{self.team.id}/hog_flow_templates/{other_team_template.id}")
        assert response.status_code == 404

        assert HogFlowTemplate.objects.filter(id=other_team_template.id).exists()

    def test_can_read_update_delete_own_team_template(self):
        """Test that users can read, update, and delete their own team templates"""
        template_data = self._create_hog_flow_data()
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", template_data)
        assert response.status_code == 201
        template_id = response.json()["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}")
        assert response.status_code == 200
        assert response.json()["id"] == template_id

        update_data = self._create_hog_flow_data()
        update_data["name"] = "Updated Template Name"
        response = self.client.patch(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}", update_data)
        assert response.status_code == 200
        assert response.json()["name"] == "Updated Template Name"

        response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}/logs")
        assert response.status_code == 200, response.json()

        response = self.client.delete(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}")
        assert response.status_code == 204

        assert not HogFlowTemplate.objects.filter(id=template_id).exists()

    def test_cannot_create_global_template_in_database(self):
        """Test that users cannot create global templates in the database (they must be in code)"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "global"

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 403
        assert "global workflow templates are stored in code" in response.json()["detail"].lower()

    def test_cannot_update_team_template_to_global_scope(self):
        """Test that users cannot update a team template to global scope"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "team"
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201
        template_id = response.json()["id"]

        update_data = self._create_hog_flow_data()
        update_data["scope"] = "global"
        update_data["name"] = "Updated Name"

        response = self.client.patch(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}", update_data)
        assert response.status_code == 403
        assert "global workflow templates are stored in code" in response.json()["detail"].lower()

    def test_updating_team_template_to_global_is_blocked(self):
        """Test that updating a team template to global scope is blocked"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "team"
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201
        template_id = response.json()["id"]

        template = HogFlowTemplate.objects.get(id=template_id)
        assert template.scope == "team"

        update_data = self._create_hog_flow_data()
        update_data["scope"] = "global"
        update_data["name"] = "Updated Name"

        response = self.client.patch(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}", update_data)
        assert response.status_code == 403
        assert "global workflow templates are stored in code" in response.json()["detail"].lower()

        template.refresh_from_db()
        assert template.scope == "team"
        assert template.name != "Updated Name"  # Update should have failed completely

    def test_staff_cannot_create_global_templates_in_database(self):
        """Test that even staff users cannot create global templates in database (must use code files)"""
        self.user.is_staff = True
        self.user.save()

        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "global"
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 403
        assert "global workflow templates are stored in code" in response.json()["detail"].lower()

    def test_public_list_flow_templates(self):
        """Test that the public endpoint returns global templates from files"""
        clear_template_cache()
        file_order = [template["id"] for template in load_global_templates()]

        # Log out to test unauthenticated access
        self.client.logout()
        response = self.client.get("/api/public_hog_flow_templates/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        # The public list sorts its own copy, so the cached order the authenticated list serves stays put.
        assert [template["id"] for template in load_global_templates()] == file_order

        # Should return file-based templates
        results = response.json()["results"]
        assert len(results) > 0, "No templates returned from public endpoint"

        # All returned templates should have scope='global'
        for template in results:
            assert template["scope"] == "global", f"Public endpoint returned non-global template: {template['id']}"

    def test_loads_templates_from_template_files(self):
        """Test that the API loads global templates from products/workflows/backend/templates/*.template.py"""
        # Clear cache to ensure we load fresh
        clear_template_cache()

        file_templates = load_global_templates()

        assert len(file_templates) > 0, "No templates loaded from template files"

        file_template_ids = {t["id"] for t in file_templates}
        file_template_names = {t["name"] for t in file_templates}

        with patch("products.workflows.backend.services.hog_flow_templates.hidden_gated_template_ids", return_value=[]):
            response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates")
        assert response.status_code == 200

        api_results = response.json()["results"]
        api_template_ids = {t["id"] for t in api_results}
        api_template_names = {t["name"] for t in api_results}

        # All file-based templates should be present in API response
        for template_id in file_template_ids:
            assert template_id in api_template_ids, f"Template {template_id} from files not found in API response"

        for template_name in file_template_names:
            assert template_name in api_template_names, (
                f"Template '{template_name}' from files not found in API response"
            )

        # Verify that file templates have scope='global'
        for template in api_results:
            if template["id"] in file_template_ids:
                assert template["scope"] == "global", f"Template {template['id']} from files should have scope='global'"

    def test_can_retrieve_individual_template_from_files(self):
        """Test that we can retrieve a specific template that's loaded from files"""
        clear_template_cache()
        file_templates = load_global_templates()

        assert len(file_templates) > 0, "No templates loaded from template files"

        # Get the first template ID
        template_id = file_templates[0]["id"]
        template_name = file_templates[0]["name"]

        # Retrieve it via the API
        response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}")
        assert response.status_code == 200, f"Failed to retrieve template {template_id}"

        retrieved = response.json()
        assert retrieved["id"] == template_id
        assert retrieved["name"] == template_name
        assert retrieved["scope"] == "global"

    def test_every_registered_template_file_loads(self):
        """The loader skips invalid templates with only a log line, so a broken file would quietly vanish from the picker."""
        clear_template_cache()
        loaded_ids = {t["id"] for t in load_global_templates()}

        for template_file in TEMPLATE_FILES:
            with open(Path(templates_module.__file__).parent / template_file, encoding="utf-8") as f:
                template_id = json.load(f)["id"]
            assert template_id in loaded_ids, f"{template_file} is registered but failed to load"

        assert len(loaded_ids) == len(TEMPLATE_FILES), "Template ids must be unique"

    def test_file_based_global_templates_not_accessible_via_write_endpoints(self):
        """Test that file-based global templates return 404 on update/delete (not in DB queryset)"""
        clear_template_cache()
        file_templates = load_global_templates()

        assert len(file_templates) > 0, "No templates loaded from template files"

        template_id = file_templates[0]["id"]

        # Try to update - returns 404 because file-based templates aren't in the DB queryset
        update_data = {"name": "Updated Template Name", "description": "Updated description"}

        response = self.client.patch(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}", update_data)
        assert response.status_code == 404

        # Try to delete - also returns 404 for the same reason
        response = self.client.delete(f"/api/projects/{self.team.id}/hog_flow_templates/{template_id}")
        assert response.status_code == 404

    def test_org_scoped_template_visible_to_other_teams_in_same_org(self):
        """Test that organization-scoped templates are visible to all teams in the same org"""
        org_template = HogFlowTemplate.objects.create(
            name="Org Template",
            team=self.team,
            scope="organization",
            trigger={"type": "event"},
            actions=[],
            created_by=self.user,
        )

        other_team = Team.objects.create(organization=self.organization, name="Other Team")

        response = self.client.get(f"/api/projects/{other_team.id}/hog_flow_templates")
        assert response.status_code == 200

        template_ids = [t["id"] for t in response.json()["results"]]
        assert str(org_template.id) in template_ids

    def test_org_scoped_template_not_visible_to_other_orgs(self):
        """Test that organization-scoped templates are NOT visible to teams in different orgs"""
        HogFlowTemplate.objects.create(
            name="Org Template",
            team=self.team,
            scope="organization",
            trigger={"type": "event"},
            actions=[],
            created_by=self.user,
        )

        other_org = Organization.objects.create(name="Other Org")
        other_org_team = Team.objects.create(organization=other_org, name="Other Org Team")
        other_user = User.objects.create_and_join(other_org, "other-org-user@posthog.com", "testpassword12345")
        self.client.force_login(other_user)

        response = self.client.get(f"/api/projects/{other_org_team.id}/hog_flow_templates")
        assert response.status_code == 200

        assert not any(t["scope"] == "organization" for t in response.json()["results"]), (
            "Org-scoped template leaked to another org"
        )

    def test_cannot_update_org_scoped_template_from_other_org(self):
        """Test that a user in Org B cannot update an org-scoped template from Org A"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "organization"
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201
        template_id = response.json()["id"]

        other_org = Organization.objects.create(name="Other Org")
        other_org_team = Team.objects.create(organization=other_org, name="Other Org Team")
        other_user = User.objects.create_and_join(other_org, "other-org-user2@posthog.com", "testpassword12345")
        self.client.force_login(other_user)

        update_data = self._create_hog_flow_data()
        update_data["name"] = "Hijacked Name"
        response = self.client.patch(
            f"/api/projects/{other_org_team.id}/hog_flow_templates/{template_id}",
            update_data,
        )
        assert response.status_code == 404

        template = HogFlowTemplate.objects.get(pk=template_id)
        assert template.name == "Test Template Flow"

    def test_can_update_org_scoped_template_from_same_org(self):
        """Test that a user on Team B can update Team A's org-scoped template within the same org"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "organization"
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201
        template_id = response.json()["id"]

        other_team = Team.objects.create(organization=self.organization, name="Other Team")

        update_data = self._create_hog_flow_data()
        update_data["name"] = "Updated By Other Team"
        response = self.client.patch(
            f"/api/projects/{other_team.id}/hog_flow_templates/{template_id}",
            update_data,
        )
        assert response.status_code == 200

        template = HogFlowTemplate.objects.get(pk=template_id)
        assert template.name == "Updated By Other Team"

    def test_can_create_org_scoped_template(self):
        """Test that users can create organization-scoped templates"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "organization"

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201, response.json()

        template = HogFlowTemplate.objects.get(pk=response.json()["id"])
        assert template.scope == "organization"

    def test_org_scoped_template_visible_to_creating_team(self):
        """Test that organization-scoped templates are also visible to the team that created them"""
        hog_flow_data = self._create_hog_flow_data()
        hog_flow_data["scope"] = "organization"

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flow_templates", hog_flow_data)
        assert response.status_code == 201
        template_id = response.json()["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/hog_flow_templates")
        assert response.status_code == 200

        template_ids = [t["id"] for t in response.json()["results"]]
        assert template_id in template_ids

    def test_support_csat_responses_template_scopes_to_csat_survey_id(self):
        clear_template_cache()
        templates = {t["id"]: t for t in load_global_templates()}
        template = templates["01a1352a-0c41-0000-8e51-47f2d6b09c3a"]

        variable_keys = [v["key"] for v in template["variables"]]
        assert "csat_survey_id" in variable_keys

        trigger_action = next(a for a in template["actions"] if a["type"] == "trigger")
        assert template["trigger"] == trigger_action["config"]

        filters = template["trigger"]["filters"]
        assert "properties" not in filters["events"][0]
        assert filters["properties"] == [
            {"key": "$survey_id", "type": "event", "value": "{variables.csat_survey_id}", "operator": "exact"},
            {"key": "$survey_completed", "type": "event", "value": True, "operator": "exact"},
            {"key": "ticket_id", "type": "event", "value": "is_set", "operator": "is_set"},
        ]

    def test_support_auto_resolve_template_shares_initial_wait_variable(self):
        clear_template_cache()
        templates = {t["id"]: t for t in load_global_templates()}
        template = templates["01a1352a-0c41-0000-a4c2-6e1d0f8b3a57"]

        variables_by_key = {v["key"]: v for v in template["variables"]}
        assert variables_by_key["initial_wait_seconds"]["default"] == "432000"

        actions_by_id = {a["id"]: a for a in template["actions"]}
        wait_config = actions_by_id["wait_5d"]["config"]
        assert "delay_duration" not in wait_config
        assert "variables.initial_wait_seconds" in wait_config["delay_until"]["expression"]
        assert "now()" not in wait_config["delay_until"]["expression"]

        branch_expr = actions_by_id["still_pending_5d"]["config"]["conditions"][0]["filters"]["properties"][0]["key"]
        assert "variables.initial_wait_seconds" in branch_expr
        assert "dateDiff('second'" in branch_expr

        assert actions_by_id["wait_2d"]["config"]["delay_duration"] == "2d"
        nudge_branch_expr = actions_by_id["still_pending_7d"]["config"]["conditions"][0]["filters"]["properties"][0][
            "key"
        ]
        assert "variables.messages_after_nudge" in nudge_branch_expr
