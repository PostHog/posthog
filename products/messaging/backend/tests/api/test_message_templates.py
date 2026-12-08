from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.api.tagged_item import set_tags_on_object
from posthog.models import Organization, Team, User

from products.cdp.backend.presentation.hog_functions import build_html_wrap_design
from products.messaging.backend.facade.testing import EMAIL_DOCUMENT_RENDERER, fake_render_email_document
from products.messaging.backend.models.message_category import MessageCategory
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.presentation.views.message_templates import DesignPatchSerializer
from products.messaging.backend.unlayer import UnlayerNotConfiguredError, UnlayerRenderError

MINIMAL_DESIGN: dict[str, Any] = {
    "counters": {"u_row": 1},
    "schemaVersion": 16,
    "body": {"id": "b", "rows": [{"id": "r", "cells": [1], "columns": [], "values": {}}], "values": {}},
}

STORED_HTML = "<p>Stored html</p>"
EDITOR_HTML = "<p>New editor html</p>"
OLD_EDITOR_HTML = "<p>Old editor export</p>"
RENDERED = "<p>Rendered from the edited design</p>"
STORED_DOCUMENT = {"version": 2, "doc": {"type": "doc", "content": []}, "html": STORED_HTML}
EDITOR_DOCUMENT = {**STORED_DOCUMENT, "html": EDITOR_HTML}
AGENT_DOC: dict[str, Any] = {
    "type": "doc",
    "content": [
        {"type": "heading", "attrs": {"level": 1}, "content": [{"type": "text", "text": "Hi"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "Body"}]},
    ],
}
EDITED_DESIGN: dict[str, Any] = {
    **MINIMAL_DESIGN,
    "body": {**MINIMAL_DESIGN["body"], "values": {"backgroundColor": "#000"}},
}


def _nested_document(depth: int) -> dict:
    node: dict = {"type": "text", "text": "deep"}
    for _ in range(depth):
        node = {"type": "blockquote", "content": [node]}
    return {"type": "doc", "content": [node]}


class TestMessageTemplatesAPI(APIBaseTest):
    def setUp(self):
        super().setUp()

        self.message_template = MessageTemplate.objects.create(
            team=self.team,
            name="Test Template",
            description="Test description",
            content={"email": {"subject": "Test Subject", "text": "Test Body"}},
            type="email",
        )

        self.other_org = Organization.objects.create(name="Other Org")
        self.other_team = Team.objects.create(organization=self.other_org, name="Other Team")
        self.other_team_template = MessageTemplate.objects.create(
            team=self.other_team,
            name="Other Team Template",
            description="Other team template description",
            content={"email": {"subject": "Other Team Subject", "text": "Other Team Body"}},
            type="email",
        )

    def test_list_message_templates(self):
        response = self.client.get(f"/api/environments/{self.team.id}/messaging_templates/")
        assert response.status_code == status.HTTP_200_OK

        response_data = response.json()
        self.assertEqual(len(response_data["results"]), 1)

        template = response_data["results"][0]
        assert template["id"] == str(self.message_template.id)
        assert template["name"] == "Test Template"
        assert template["description"] == "Test description"
        # templating is injected by the serializer default for legacy rows that never stored it
        assert template["content"] == {
            "templating": "liquid",
            "email": {"subject": "Test Subject", "text": "Test Body"},
        }
        assert template["type"] == "email"

    def test_list_pages_templates_with_equal_created_at_by_descending_id(self):
        ids = [UUID(int=n) for n in (1, 2, 3)]
        for template_id in ids:
            MessageTemplate.objects.create(id=template_id, team=self.team, name=str(template_id), type="email")
        MessageTemplate.objects.filter(id__in=ids).update(created_at=datetime(2100, 1, 1, tzinfo=UTC))

        pages = [
            [
                row["id"]
                for row in self.client.get(
                    f"/api/environments/{self.team.id}/messaging_templates/?limit=2&offset={offset}"
                ).json()["results"]
            ]
            for offset in (0, 2)
        ]

        assert pages == [[str(ids[2]), str(ids[1])], [str(ids[0]), str(self.message_template.id)]]

    @parameterized.expand(
        [
            ("all", "", {"Test Template", "Password reset", "Receipt"}),
            ("transactional", "transactional=true", {"Password reset", "Receipt"}),
            ("not transactional", "transactional=false", {"Test Template"}),
            ("search by name", "search=RESET", {"Password reset"}),
            ("search by description", "search=confirmation", {"Receipt"}),
            ("search by tag", "search=bill", {"Receipt"}),
            ("creator", "created_by={me}", {"Password reset"}),
            ("creator and transactional", "created_by={other}&transactional=true", {"Receipt"}),
            ("one tag", "tags=auth", {"Password reset"}),
            ("tag in another case", "tags=Auth", {"Password reset"}),
            ("any of several tags", "tags=auth&tags=billing", {"Password reset", "Receipt"}),
            ("tag and search", "tags=auth&tags=billing&search=receipt", {"Receipt"}),
        ]
    )
    def test_list_filters_templates(self, _name: str, query: str, expected: set[str]) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@example.com", None)
        for name, description, creator, tags in (
            ("Password reset", "", self.user, ["auth", "transactional"]),
            ("Receipt", "Order confirmation", other_user, ["billing", "transactional"]),
        ):
            template = MessageTemplate.objects.create(
                team=self.team,
                name=name,
                description=description,
                type="email",
                transactional_hog_flow_id=UUID(int=len(name)),
                created_by=creator,
            )
            set_tags_on_object(tags, template)
        MessageTemplate.objects.filter(id=self.other_team_template.id).update(
            transactional_hog_flow_id=UUID(int=1), created_by=self.user
        )
        set_tags_on_object(["auth", "billing"], self.other_team_template)
        MessageTemplate.objects.create(
            team=self.team,
            name="Deleted reset",
            type="email",
            transactional_hog_flow_id=UUID(int=2),
            deleted=True,
            created_by=self.user,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/messaging_templates/?{query.format(me=self.user.id, other=other_user.id)}"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["count"] == len(expected)
        assert {row["name"] for row in response.json()["results"]} == expected

    @parameterized.expand([("full", "", True), ("basic", "&basic=true", False)])
    def test_list_leaves_out_content_only_for_basic_rows(self, _name: str, query: str, has_content: bool) -> None:
        drafted = MessageTemplate.objects.create(
            team=self.team,
            name="Password reset",
            type="email",
            content={"email": {"subject": "Reset", "html": "<p>Reset</p>"}},
            draft_content={"email": {"subject": "Reset now"}},
            transactional_hog_flow_id=UUID(int=1),
            created_by=self.user,
        )
        MessageTemplate.objects.create(
            team=self.team, name="Receipt", type="email", transactional_hog_flow_id=UUID(int=2)
        )

        response = self.client.get(f"/api/projects/{self.team.id}/messaging_templates/?transactional=true{query}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        rows = {row["name"]: row for row in response.json()["results"]}
        assert {name: row["has_draft"] for name, row in rows.items()} == {"Password reset": True, "Receipt": False}
        assert rows["Password reset"]["id"] == str(drafted.id)
        assert rows["Password reset"]["transactional_hog_flow_id"] == str(UUID(int=1))
        assert rows["Password reset"]["created_by"]["id"] == self.user.id
        assert all(("content" in row) == has_content for row in rows.values())
        assert all(("draft_content" in row) == has_content for row in rows.values())

    def test_tags_round_trip_through_create_update_and_list(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            {
                "name": "Tagged",
                "content": {"email": {"subject": "Hi", "text": "Body"}},
                "type": "email",
                "tags": ["Onboarding", "growth"],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        template_id = response.json()["id"]
        assert response.json()["tags"] == ["growth", "onboarding"]

        url = f"/api/projects/{self.team.id}/messaging_templates/{template_id}/"
        response = self.client.patch(url, {"name": "Renamed"}, format="json")
        assert response.json()["tags"] == ["growth", "onboarding"]

        response = self.client.patch(url, {"tags": ["growth"]}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["tags"] == ["growth"]

        listed = self.client.get(f"/api/projects/{self.team.id}/messaging_templates/").json()["results"]
        assert {row["id"]: row["tags"] for row in listed}[template_id] == ["growth"]

        response = self.client.patch(url, {"tags": []}, format="json")
        assert response.json()["tags"] == []

    def test_click_tracking_enabled_round_trips_and_appears_in_basic_list(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            {
                "name": "Password reset",
                "content": {"email": {"subject": "Reset", "text": "Body"}},
                "type": "email",
                "sensitive": True,
                "click_tracking_enabled": True,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        template_id = response.json()["id"]
        assert response.json()["click_tracking_enabled"] is True

        url = f"/api/projects/{self.team.id}/messaging_templates/{template_id}/"
        renamed = self.client.patch(url, {"name": "Renamed"}, format="json")
        assert renamed.status_code == status.HTTP_200_OK, renamed.json()
        assert renamed.json()["click_tracking_enabled"] is True

        disabled = self.client.patch(url, {"click_tracking_enabled": False}, format="json")
        assert disabled.status_code == status.HTTP_200_OK, disabled.json()
        assert disabled.json()["click_tracking_enabled"] is False

        basic_rows = {
            row["id"]: row
            for row in self.client.get(f"/api/projects/{self.team.id}/messaging_templates/?basic=true").json()[
                "results"
            ]
        }
        assert basic_rows[template_id]["click_tracking_enabled"] is False

        cleared = self.client.patch(url, {"click_tracking_enabled": None}, format="json")
        assert cleared.status_code == status.HTTP_200_OK, cleared.json()
        assert cleared.json()["click_tracking_enabled"] is None

    @parameterized.expand(
        [
            ("same_sensitivity_keeps_override", True, True, {"sensitive": True}, True),
            ("flipping_off_resets_override", True, True, {"sensitive": False}, None),
            ("flipping_on_resets_override", False, False, {"sensitive": True}, None),
            (
                "flip_with_explicit_value_keeps_sent_value",
                False,
                None,
                {"sensitive": True, "click_tracking_enabled": True},
                True,
            ),
        ]
    )
    def test_click_tracking_enabled_resets_when_sensitivity_changes_unless_sent(
        self,
        _name: str,
        initial_sensitive: bool,
        initial_clicks: bool | None,
        patch_body: dict[str, Any],
        expected: bool | None,
    ):
        template = MessageTemplate.objects.create(
            team=self.team,
            name="Password reset",
            content={"email": {"subject": "Reset", "text": "Body"}},
            type="email",
            sensitive=initial_sensitive,
            click_tracking_enabled=initial_clicks,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{template.id}/", patch_body, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["click_tracking_enabled"] is expected

    @parameterized.expand(
        [
            ("non_sensitive_opt_out", False, False),
            ("sensitive_opt_out", True, False),
            ("sensitive_opt_in", True, True),
        ]
    )
    def test_form_put_omitting_click_tracking_enabled_preserves_existing_setting(
        self, _name: str, initial_sensitive: bool, initial_clicks: bool
    ):
        template = MessageTemplate.objects.create(
            team=self.team,
            name="Receipt",
            content={"email": {"subject": "Receipt", "text": "Body"}},
            type="email",
            sensitive=initial_sensitive,
            click_tracking_enabled=initial_clicks,
        )

        response = self.client.put(
            f"/api/projects/{self.team.id}/messaging_templates/{template.id}/",
            {"name": "Renamed receipt"},
            format="multipart",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["sensitive"] is initial_sensitive
        assert response.json()["click_tracking_enabled"] is initial_clicks
        template.refresh_from_db()
        assert template.sensitive is initial_sensitive
        assert template.click_tracking_enabled is initial_clicks

    def test_rejects_a_tag_that_grows_past_the_column_limit_when_lowercased(self):
        # "\u0130" lowercases to two code points, so 128 of them fit the field but not Tag.name.
        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/",
            {"tags": ["\u0130" * 128]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_tags_only_update_leaves_the_template_row_alone(self):
        before = MessageTemplate.objects.get(pk=self.message_template.id).updated_at

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/",
            {"tags": ["growth"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["tags"] == ["growth"]
        # A row save here would write back every column this request read, losing a concurrent content edit.
        assert MessageTemplate.objects.get(pk=self.message_template.id).updated_at == before

    @parameterized.expand(
        [
            ("no_sender", None),
            ("blank_sender", ""),
            ("destination_sender", "Hedgebox <hello@example.com>"),
            ("sender_without_an_id", {"name": "Hedgebox"}),
        ]
    )
    def test_retrieve_message_template(self, _name: str, stored_sender: Any) -> None:
        if stored_sender is not None:
            email = {**self.message_template.content["email"], "from": stored_sender}
            MessageTemplate.objects.filter(id=self.message_template.id).update(content={"email": email})
        listed = self.client.get(f"/api/environments/{self.team.id}/messaging_templates/")
        assert listed.status_code == status.HTTP_200_OK
        response = self.client.get(f"/api/environments/{self.team.id}/messaging_templates/{self.message_template.id}/")
        assert response.status_code == status.HTTP_200_OK

        template = response.json()
        assert template["id"] == str(self.message_template.id)
        assert template["name"] == "Test Template"
        assert template["description"] == "Test description"
        assert template["content"] == {
            "templating": "liquid",
            "email": {"subject": "Test Subject", "text": "Test Body"},
        }
        assert template["type"] == "email"

    def test_cannot_access_other_teams_templates(self):
        response = self.client.get(f"/api/environments/{self.other_team.id}/messaging_templates/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

        response = self.client.get(
            f"/api/environments/{self.team.id}/messaging_templates/{self.other_team_template.id}/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_authentication_required(self):
        self.client.logout()
        response = self.client.get(f"/api/environments/{self.team.id}/messaging_templates/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_delete_operation_not_allowed(self):
        response = self.client.delete(
            f"/api/environments/{self.team.id}/messaging_templates/{self.message_template.id}/"
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    @parameterized.expand(
        [
            (
                "create_without_subject",
                "post",
                False,
                {"name": "No Subject Template", "content": {"email": {"html": "<p>Hello</p>"}}, "type": "email"},
            ),
            ("update_with_blank_subject", "patch", True, {"content": {"email": {"subject": "", "html": "<p>Hi</p>"}}}),
        ]
    )
    def test_email_content_without_subject_fails(self, _name, method, detail, body):
        url = f"/api/environments/{self.team.id}/messaging_templates/"
        if detail:
            url += f"{self.message_template.id}/"

        response = getattr(self.client, method)(url, data=body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    @parameterized.expand(
        [
            # The editor's blank template carries an empty sender.
            ("blank_template", ""),
            # A destination's "Save as new template" carries its sender string.
            ("destination_sender", "Hedgebox <hello@example.com>"),
        ]
    )
    @patch("products.messaging.backend.presentation.views.message_templates.report_user_action")
    def test_create_email_template_with_subject_succeeds(self, _name: str, sender: str, mock_report: Any) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_templates/",
            data={
                "name": "Valid Template",
                "content": {"email": {"subject": "Hello", "html": "<p>Hello</p>", "from": sender}},
                "type": "email",
                "sensitive": True,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["name"] == "Valid Template"
        assert response.json()["sensitive"] is True
        assert MessageTemplate.objects.get(id=response.json()["id"]).sensitive is True
        assert response.json()["content"]["email"]["subject"] == "Hello"
        assert "from" not in response.json()["content"]["email"]
        # The AI-first experiment counts creations from the editor and the agent with this one event.
        mock_report.assert_called_once()
        assert mock_report.call_args.args[1] == "message_template_created"
        assert mock_report.call_args.args[2]["template_id"] == response.json()["id"]
        assert mock_report.call_args.kwargs["team"] == self.team
        assert mock_report.call_args.kwargs["organization"] == self.organization

    def test_create_with_html_only_wraps_design_without_rerendering(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_templates/",
            data={
                "name": "HTML only",
                "content": {"email": {"subject": "Hello", "html": "<p>Hello</p>"}},
                "type": "email",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        email = response.json()["content"]["email"]
        assert email["html"] == "<p>Hello</p>"
        contents = email["design"]["body"]["rows"][0]["columns"][0]["contents"]
        assert contents[0]["type"] == "html"
        assert contents[0]["values"]["html"] == "<p>Hello</p>"

    @parameterized.expand(
        [
            ("stale_wrap_is_rebuilt", "<p>New copy</p>", "<p>New copy</p>"),
            ("wrap_with_appended_copy_is_rebuilt", "<p>Old copy</p><p>Footer</p>", "<p>Old copy</p><p>Footer</p>"),
            (
                "wrap_with_its_unlayer_render_is_kept",
                '<html><body class="clean-body u_body"><div class="u-row"><p>Old copy</p></div></body></html>',
                "<p>Old copy</p>",
            ),
        ]
    )
    def test_update_with_html_and_wrap_design(self, _name, html, expected_block_html):
        self.message_template.content = {
            "email": {"subject": "Hi", "html": "<p>Old copy</p>", "design": build_html_wrap_design("<p>Old copy</p>")}
        }
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/",
            data={
                "content": {
                    "email": {"subject": "Hi", "html": html, "design": build_html_wrap_design("<p>Old copy</p>")}
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.message_template.refresh_from_db()
        email = self.message_template.content["email"]
        assert email["html"] == html
        assert email["design"] == build_html_wrap_design(expected_block_html)

    def test_create_email_template_without_email_content_succeeds(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_templates/",
            data={
                "name": "No Email Content",
                "type": "email",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

    def test_create_defaults_templating_to_liquid(self):
        """Authored HTML is full of braces (CSS, Liquid) — anything not explicitly
        'liquid' is hog-transpiled downstream, where '{' is syntax and compilation fails."""
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_templates/",
            data={
                "name": "No templating set",
                "content": {"email": {"subject": "Hi", "html": "<style>.a{color:red}</style><p>{{ greeting }}</p>"}},
                "type": "email",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["content"]["templating"] == "liquid"

    def test_create_rejects_hog_templating(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_templates/",
            data={
                "name": "Hog attempt",
                "content": {"templating": "hog", "email": {"subject": "Hi", "html": "<p>Hi</p>"}},
                "type": "email",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "templating" in str(response.json())

    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_create_with_design_only_renders_html_server_side(self, mock_render):
        mock_render.return_value = "<html><body>Rendered</body></html>"

        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            data={
                "name": "Design-first template",
                "content": {"email": {"subject": "Hi", "design": MINIMAL_DESIGN}},
                "type": "email",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        mock_render.assert_called_once_with(MINIMAL_DESIGN)
        email = response.json()["content"]["email"]
        assert email["html"] == "<html><body>Rendered</body></html>"
        assert email["design"] == MINIMAL_DESIGN

    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_create_with_document_only_stores_what_the_editor_would(self, _renderer):
        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            data={
                "name": "Agent template",
                "content": {"email": {"subject": "Hi", "design": {"emailDocument": {"doc": AGENT_DOC}}}},
                "type": "email",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        stored = MessageTemplate.objects.get(pk=response.json()["id"]).content["email"]
        rendered = fake_render_email_document(AGENT_DOC)
        assert (stored["html"], stored["text"], stored["design"]) == (rendered.html, rendered.text, rendered.design)

    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_resending_the_document_of_a_plain_text_template_keeps_it_plain_text(self, _renderer, unlayer_render):
        stored = fake_render_email_document(AGENT_DOC)
        self.message_template.content = {
            "email": {"subject": "Hi", "html": "", "text": "Plain only", "design": stored.design}
        }
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/",
            data={"content": {"email": {"subject": "New subject", "design": {"emailDocument": {"doc": AGENT_DOC}}}}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.message_template.refresh_from_db()
        email = self.message_template.content["email"]
        assert (email["subject"], email["html"], email["text"]) == ("New subject", "", "Plain only")
        unlayer_render.assert_not_called()

    @parameterized.expand(
        [
            ("content", {"type": "doc"}, "can't open in the editor"),
            ("draft_content", _nested_document(70), "nested more than"),
        ]
    )
    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_create_with_invalid_document_returns_400(self, field, doc, message, _renderer):
        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            data={
                "name": "Agent template",
                field: {"email": {"subject": "Hi", "design": {"emailDocument": {"doc": doc}}}},
                "type": "email",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert message in str(response.json())

    @parameterized.expand([("string_design", "not a design"), ("list_document", {"emailDocument": ["x"]})])
    def test_a_draft_with_a_malformed_design_is_not_a_server_error(self, _name, design):
        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            data={"name": "Draft", "draft_content": {"email": {"subject": "Hi", "design": design}}, "type": "email"},
            format="json",
        )

        assert response.status_code < 500, response.content

    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_create_with_design_and_html_keeps_submitted_html(self, mock_render):
        """The visual editor exports html from the design client-side and submits both —
        a present html is trusted, not re-rendered."""
        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            data={
                "name": "Editor-saved template",
                "content": {
                    "email": {
                        "subject": "Hi",
                        "preheader": "A quick heads-up",
                        "html": "<p>Editor export</p>",
                        "design": MINIMAL_DESIGN,
                    }
                },
                "type": "email",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        mock_render.assert_not_called()
        email = MessageTemplate.objects.get(id=response.json()["id"]).content["email"]
        assert email["html"] == "<p>Editor export</p>"
        assert email["preheader"] == "A quick heads-up"

    @parameterized.expand(
        [
            ("render_failure", UnlayerRenderError("Unlayer returned 500"), "Rendering the design"),
            ("not_configured", UnlayerNotConfiguredError(), "not configured"),
        ]
    )
    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_create_with_design_render_error_returns_400(self, _name, side_effect, expected_message, mock_render):
        mock_render.side_effect = side_effect

        response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            data={
                "name": "Design-first template",
                "content": {"email": {"subject": "Hi", "design": MINIMAL_DESIGN}},
                "type": "email",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert expected_message in str(response.json())

    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_update_with_design_only_renders_html_server_side(self, mock_render):
        mock_render.return_value = "<html><body>Re-rendered</body></html>"

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/",
            data={"content": {"email": {"subject": "Updated", "design": MINIMAL_DESIGN}}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        mock_render.assert_called_once_with(MINIMAL_DESIGN)
        self.message_template.refresh_from_db()
        assert self.message_template.content["email"]["html"] == "<html><body>Re-rendered</body></html>"

    @parameterized.expand(
        [
            ("agent_edits_design_and_resends_stored_html", EDITED_DESIGN, STORED_DOCUMENT, STORED_HTML, RENDERED, None),
            ("agent_edits_design_without_html", EDITED_DESIGN, STORED_DOCUMENT, None, RENDERED, None),
            ("agent_strips_document_and_resends_stored_html", EDITED_DESIGN, None, STORED_HTML, RENDERED, None),
            (
                "new_editor_saves_its_own_edit",
                EDITED_DESIGN,
                EDITOR_DOCUMENT,
                EDITOR_HTML,
                EDITOR_HTML,
                EDITOR_DOCUMENT,
            ),
            ("old_editor_saves_over_it", EDITED_DESIGN, None, OLD_EDITOR_HTML, OLD_EDITOR_HTML, None),
            ("resave_without_changes", MINIMAL_DESIGN, STORED_DOCUMENT, STORED_HTML, STORED_HTML, STORED_DOCUMENT),
        ]
    )
    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_update_of_new_editor_email(
        self, _name, sent_design, sent_document, sent_html, expected_html, expected_document, mock_render
    ):
        mock_render.return_value = RENDERED
        self.message_template.content = {
            "email": {
                "subject": "Hi",
                "html": STORED_HTML,
                "design": {**MINIMAL_DESIGN, "emailDocument": STORED_DOCUMENT},
            }
        }
        self.message_template.save()
        sent: dict[str, Any] = {"subject": "Hi", "design": dict(sent_design)}
        if sent_document:
            sent["design"]["emailDocument"] = sent_document
        if sent_html:
            sent["html"] = sent_html

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/",
            data={"content": {"email": sent}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        email = MessageTemplate.objects.get(id=self.message_template.id).content["email"]
        assert email["html"] == expected_html
        assert email["design"] == (
            {**sent_design, "emailDocument": expected_document} if expected_document else sent_design
        )

    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_update_with_only_the_new_editor_document_keeps_the_stored_html(self, mock_render):
        self.message_template.content = {
            "email": {
                "subject": "Hi",
                "html": STORED_HTML,
                "design": {**MINIMAL_DESIGN, "emailDocument": STORED_DOCUMENT},
            }
        }
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/",
            data={
                "content": {
                    "email": {"subject": "Hi", "html": STORED_HTML, "design": {"emailDocument": STORED_DOCUMENT}}
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        mock_render.assert_not_called()
        assert MessageTemplate.objects.get(id=self.message_template.id).content["email"]["html"] == STORED_HTML

    def test_cannot_bind_template_to_other_teams_message_category_via_patch(self):
        """Regression: PATCH must not accept a MessageCategory pk owned by a different team."""
        foreign_category = MessageCategory.objects.create(team=self.other_team, key="foreign-key", name="Foreign")

        response = self.client.patch(
            f"/api/environments/{self.team.id}/messaging_templates/{self.message_template.id}/",
            data={"message_category": str(foreign_category.id)},
            format="json",
        )

        # TeamScopedPrimaryKeyRelatedField restricts the queryset to the caller's
        # team, so the foreign id is unknown — DRF returns 400.
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        self.message_template.refresh_from_db()
        assert self.message_template.message_category_id is None

    @parameterized.expand(
        [
            ("list_with_read_scope", ["hog_flow:read"], "get", None, status.HTTP_200_OK),
            ("retrieve_with_read_scope", ["hog_flow:read"], "get", "detail", status.HTTP_200_OK),
            ("create_with_write_scope", ["hog_flow:write"], "post", None, status.HTTP_201_CREATED),
            ("update_with_write_scope", ["hog_flow:write"], "patch", "detail", status.HTTP_200_OK),
            ("create_with_read_scope_forbidden", ["hog_flow:read"], "post", None, status.HTTP_403_FORBIDDEN),
            ("update_with_read_scope_forbidden", ["hog_flow:read"], "patch", "detail", status.HTTP_403_FORBIDDEN),
            ("list_with_unrelated_scope_forbidden", ["insight:read"], "get", None, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_personal_api_key_scope_enforcement(self, _name, scopes, method, target, expected_status):
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        base_url = f"/api/projects/{self.team.id}/messaging_templates/"
        url = f"{base_url}{self.message_template.id}/" if target == "detail" else base_url
        data = (
            {
                "name": "API key template",
                "content": {"email": {"subject": "Hi", "html": "<p>Hi</p>"}},
                "type": "email",
            }
            if method in ("post", "patch")
            else None
        )

        response = getattr(self.client, method)(url, data=data, format="json")
        assert response.status_code == expected_status, response.json()

    @patch("products.messaging.backend.presentation.views.message_templates.publish_resource_edited")
    def test_update_replaces_content_wholesale(self, mock_emit):
        """The content JSONField is replaced as a unit on update, never deep-merged —
        a payload without design makes the submitted html canonical."""
        self.message_template.content = {
            "email": {"subject": "Old", "html": "<p>Old</p>", "design": {"body": {"rows": []}}}
        }
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/",
            data={"content": {"email": {"subject": "New", "html": "<p>New</p>"}}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.message_template.refresh_from_db()
        email = self.message_template.content["email"]
        assert email["subject"] == "New"
        assert email["html"] == "<p>New</p>"
        # The stored design is a wrap of the new html, not a merge of the old design
        assert email["design"]["body"]["rows"][0]["columns"][0]["contents"][0]["values"]["html"] == "<p>New</p>"
        self._assert_resource_edited_emitted(mock_emit)

    def _assert_resource_edited_emitted(self, mock_emit):
        assert mock_emit.call_count == 1
        kwargs = mock_emit.call_args.kwargs
        assert kwargs["resource_type"] == "MessageTemplate"
        assert kwargs["resource_id"] == str(self.message_template.id)
        assert kwargs["updated_at"] == self.message_template.updated_at.isoformat()
        assert kwargs["actor_user_id"] == self.user.id

    def test_personal_api_key_cannot_access_other_teams_template(self):
        api_key = self.create_personal_api_key_with_scopes(["hog_flow:read"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = self.client.get(f"/api/projects/{self.team.id}/messaging_templates/{self.other_team_template.id}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand([("other_own_category",), ("empty_string",), ("null",)])
    def test_patch_sets_or_clears_own_teams_message_category(self, sent: str):
        current = MessageCategory.objects.create(team=self.team, key="current-key", name="Current")
        other = MessageCategory.objects.create(team=self.team, key="own-key", name="Own")
        self.message_template.message_category = current
        self.message_template.save()
        value, expected = {
            "other_own_category": (str(other.id), other.id),
            "empty_string": ("", None),
            "null": (None, None),
        }[sent]

        response = self.client.patch(
            f"/api/environments/{self.team.id}/messaging_templates/{self.message_template.id}/",
            data={"message_category": value},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["message_category"] == (str(expected) if expected else None)
        self.message_template.refresh_from_db()
        assert self.message_template.message_category_id == expected

    def test_detail_options_describes_writable_fields(self):
        response = self.client.options(f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert "message_category" in response.json()["actions"]["PUT"]

    def _design_with_text(self) -> dict:
        return {
            "counters": {"u_row": 1, "u_column": 1, "u_content_text": 1},
            "schemaVersion": 16,
            "body": {
                "id": "body1",
                "rows": [
                    {
                        "id": "row1",
                        "cells": [1],
                        "columns": [
                            {
                                "id": "col1",
                                "contents": [{"id": "txt1", "type": "text", "values": {"text": "<p>Old</p>"}}],
                                "values": {},
                            }
                        ],
                        "values": {},
                    }
                ],
                "values": {},
            },
        }

    @patch("products.messaging.backend.presentation.views.message_templates.publish_resource_edited")
    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_design_patch_updates_one_block_and_rerenders(self, mock_render, mock_emit):
        mock_render.return_value = "<html>patched</html>"
        self.message_template.content = {"email": {"subject": "Hi", "design": self._design_with_text()}}
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
            data={"operations": [{"op": "update_content", "id": "txt1", "patch": {"values": {"text": "<p>New</p>"}}}]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.message_template.refresh_from_db()
        email = self.message_template.content["email"]
        assert email["design"]["body"]["rows"][0]["columns"][0]["contents"][0]["values"]["text"] == "<p>New</p>"
        # subject is preserved; html re-rendered from the patched design
        assert email["subject"] == "Hi"
        assert email["html"] == "<html>patched</html>"
        mock_render.assert_called_once()
        self._assert_resource_edited_emitted(mock_emit)

    @patch("products.messaging.backend.presentation.views.message_templates.publish_resource_edited")
    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_design_patch_with_document_operations_renders_the_edited_document(self, _renderer, _emit):
        rendered = fake_render_email_document(AGENT_DOC)
        self.message_template.content = {
            "email": {"subject": "Hi", "html": rendered.html, "text": rendered.text, "design": rendered.design}
        }
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
            data={"operations": [{"op": "remove_node", "path": [1]}]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.message_template.refresh_from_db()
        edited = fake_render_email_document({**AGENT_DOC, "content": AGENT_DOC["content"][:1]})
        email = self.message_template.content["email"]
        assert (email["html"], email["text"], email["design"]) == (edited.html, edited.text, edited.design)

    @patch("products.messaging.backend.presentation.views.message_templates.publish_resource_edited")
    def test_design_patch_conflicts_when_the_email_changes_while_the_document_renders(self, _emit):
        rendered = fake_render_email_document(AGENT_DOC)
        self.message_template.content = {
            "email": {"subject": "Hi", "html": rendered.html, "text": rendered.text, "design": rendered.design}
        }
        self.message_template.save()

        def render_while_someone_saves(doc, **kwargs):
            MessageTemplate.objects.filter(pk=self.message_template.pk).update(
                content={"email": {**self.message_template.content["email"], "subject": "Saved meanwhile"}}
            )
            return fake_render_email_document(doc)

        with patch(EMAIL_DOCUMENT_RENDERER, side_effect=render_while_someone_saves):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
                data={"operations": [{"op": "remove_node", "path": [1]}]},
                format="json",
            )

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        self.message_template.refresh_from_db()
        email = self.message_template.content["email"]
        assert (email["subject"], email["html"]) == ("Saved meanwhile", rendered.html)

    @patch("products.messaging.backend.presentation.views.message_templates.publish_resource_edited")
    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_design_patch_unknown_id_leaves_template_untouched(self, mock_render, mock_emit):
        mock_render.return_value = "<html>x</html>"
        original = self._design_with_text()
        self.message_template.content = {"email": {"subject": "Hi", "design": original}}
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
            data={"operations": [{"op": "update_content", "id": "nope", "patch": {"values": {}}}]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        self.message_template.refresh_from_db()
        assert self.message_template.content["email"]["design"] == original
        mock_render.assert_not_called()
        mock_emit.assert_not_called()

    def test_design_patch_without_design_returns_400(self):
        # self.message_template has no design in content.email
        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
            data={"operations": [{"op": "update_content", "id": "txt1", "patch": {"values": {}}}]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "no editable design" in str(response.json())

    def test_design_patch_empty_operations_returns_400(self):
        self.message_template.content = {"email": {"subject": "Hi", "design": self._design_with_text()}}
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
            data={"operations": []},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_design_patch_missing_required_op_field_returns_400(self):
        self.message_template.content = {"email": {"subject": "Hi", "design": self._design_with_text()}}
        self.message_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
            data={"operations": [{"op": "update_content", "id": "txt1"}]},  # missing patch
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_design_patch_requires_write_scope(self):
        self.message_template.content = {"email": {"subject": "Hi", "design": self._design_with_text()}}
        self.message_template.save()
        api_key = self.create_personal_api_key_with_scopes(["hog_flow:read"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
            data={"operations": [{"op": "update_content", "id": "txt1", "patch": {"values": {}}}]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @patch("products.messaging.backend.presentation.views.message_templates.render_design_html")
    def test_design_patch_allows_write_scoped_personal_api_key(self, mock_render):
        # Regression: the design action must declare hog_flow:write so MCP / personal API key callers
        # aren't rejected as "action does not support personal API key access".
        mock_render.return_value = "<html>ok</html>"
        self.message_template.content = {"email": {"subject": "Hi", "design": self._design_with_text()}}
        self.message_template.save()
        api_key = self.create_personal_api_key_with_scopes(["hog_flow:write"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.message_template.id}/design/",
            data={"operations": [{"op": "update_content", "id": "txt1", "patch": {"values": {"text": "<p>Hi</p>"}}}]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_design_patch_cannot_touch_other_teams_template(self):
        self.other_team_template.content = {"email": {"subject": "Hi", "design": self._design_with_text()}}
        self.other_team_template.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/messaging_templates/{self.other_team_template.id}/design/",
            data={"operations": [{"op": "update_content", "id": "txt1", "patch": {"values": {}}}]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestDesignPatchSerializer(SimpleTestCase):
    def test_too_many_operations_are_refused_before_each_one_is_validated(self) -> None:
        serializer = DesignPatchSerializer(data={"operations": [{"op": "unknown"}] * 101})

        assert not serializer.is_valid()
        assert [error.code for error in serializer.errors["operations"]] == ["max_length"]
