import time
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import serializers

from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.messaging.backend import email_document
from products.messaging.backend.email_document import MAX_CONCURRENT_RENDERS_PER_PROJECT
from products.messaging.backend.facade.api import UnlayerRenderError
from products.messaging.backend.facade.testing import (
    EMAIL_DOCUMENT_RENDERER,
    create_message_template_for_test,
    fake_render_email_document,
)
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.presentation.views.hog_flow import (
    MAX_EMAIL_DOCUMENT_RENDERS_PER_SAVE,
    HogFlowActionEmailUpdateSerializer,
    _existing_email_from_by_action,
    _prerender_email_documents,
    _stored_action_email_value,
    edit_workflow_content as original_edit_workflow_content,
)

webhook_template = MOCK_NODE_TEMPLATES[0]

RENDER_PATH = "products.workflows.backend.services.hog_flow_email_design.render_design_html"
HOG_FLOW_VIEWS = "products.workflows.backend.presentation.views.hog_flow"
RENDERED_HTML = "<html>rendered</html>"
AGENT_DOC = {
    "type": "doc",
    "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "Hi"}]},
        {"type": "emailButton", "attrs": {"href": "https://example.com"}, "content": [{"type": "text", "text": "Go"}]},
    ],
}


def _email_function_template() -> dict:
    template = deepcopy(webhook_template)
    template["id"] = "template-email"
    template["name"] = "Email"
    template["inputs_schema"] = [
        {
            "key": "email",
            "type": "native_email",
            "label": "Email",
            "secret": False,
            "hidden": False,
            "required": True,
            "templating": "liquid",
        }
    ]
    return template


def _design() -> dict:
    return {
        "counters": {"u_row": 1, "u_column": 1, "u_content_text": 1},
        "schemaVersion": 16,
        "body": {
            "id": "body_1",
            "rows": [
                {
                    "id": "row_1",
                    "cells": [1],
                    "columns": [
                        {
                            "id": "col_1",
                            "contents": [{"id": "text_1", "type": "text", "values": {"text": "<p>Hello</p>"}}],
                            "values": {},
                        }
                    ],
                    "values": {},
                }
            ],
            "values": {},
        },
    }


def _email_value(with_design: bool = True) -> dict:
    value = {
        "to": {"email": "{{ person.properties.email }}", "name": ""},
        "from": "noreply@example.com",
        "subject": "Old subject",
        "preheader": "Old preheader",
        "text": "Hello",
        "html": "<p>Hello</p>",
    }
    if with_design:
        value["design"] = _design()
    return value


def _trigger_action() -> dict:
    return {
        "id": "trigger_node",
        "name": "trigger_1",
        "type": "trigger",
        "config": {
            "type": "event",
            "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
        },
    }


def _email_action(with_design: bool = True) -> dict:
    return {
        "id": "email_1",
        "name": "Email step",
        "type": "function_email",
        "config": {
            "template_id": "template-email",
            "inputs": {"email": {"value": _email_value(with_design), "templating": "liquid"}},
        },
    }


def _webhook_action() -> dict:
    return {
        "id": "action_1",
        "name": "action_1",
        "type": "function",
        "config": {"template_id": "template-webhook", "inputs": {"url": {"value": "https://example.com"}}},
    }


def _stored_email_value(flow: HogFlow, from_draft: bool = False) -> dict:
    actions = ((flow.draft or {}).get("actions") if from_draft else flow.actions) or []
    action = next(a for a in actions if a["id"] == "email_1")
    return action["config"]["inputs"]["email"]["value"]


class TestHogFlowActionEmailAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        sync_template_to_db(webhook_template)
        sync_template_to_db(_email_function_template())

    def _create_flow(self, status: str = "draft", with_design: bool = True) -> str:
        flow = {
            "name": "Email Flow",
            "status": "draft",
            "actions": [_trigger_action(), _email_action(with_design), _webhook_action()],
            "edges": [
                {"from": "trigger_node", "to": "email_1", "type": "continue"},
                {"from": "email_1", "to": "action_1", "type": "continue"},
            ],
        }
        create = self.client.post(f"/api/projects/{self.team.id}/hog_flows", flow)
        assert create.status_code == 201, create.json()
        flow_id = create.json()["id"]
        if status != "draft":
            activate = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": status})
            assert activate.status_code == 200, activate.json()
        return flow_id

    def _patch_email(self, flow_id: str, body: dict, action_id: str = "email_1", mcp: bool = True):
        url = f"/api/projects/{self.team.id}/hog_flows/{flow_id}/actions/{action_id}/email"
        if mcp:
            return self.client.patch(url, body, HTTP_X_POSTHOG_CLIENT="mcp")
        return self.client.patch(url, body)

    def test_html_only_email_saves_with_design_wrapping_the_html(self):
        flow_id = self._create_flow(with_design=False)

        value = _stored_email_value(HogFlow.objects.get(id=flow_id))

        assert value["html"] == "<p>Hello</p>"
        contents = value["design"]["body"]["rows"][0]["columns"][0]["contents"]
        assert contents[0]["type"] == "html"
        assert contents[0]["values"]["html"] == "<p>Hello</p>"

    @parameterized.expand([("old_editor_design", False), ("saved_by_new_editor", True)])
    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_design_op_updates_block_and_rerenders_html(self, _name, saved_by_new_editor, mock_render):
        flow_id = self._create_flow()
        if saved_by_new_editor:
            flow = HogFlow.objects.get(pk=flow_id)
            value = _stored_email_value(flow)
            value["design"]["emailDocument"] = {"version": 2, "doc": {"type": "doc"}, "html": value["html"]}
            flow.save()
        response = self._patch_email(
            flow_id,
            {
                "operations": [
                    {"op": "update_content", "id": "text_1", "patch": {"values": {"text": "<p>New copy</p>"}}}
                ]
            },
        )
        assert response.status_code == 200, response.json()

        email = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        contents = email["design"]["body"]["rows"][0]["columns"][0]["contents"]
        assert contents[0]["values"]["text"] == "<p>New copy</p>"
        # html is re-rendered from the patched design so the sent email can't go stale.
        assert email["html"] == RENDERED_HTML
        assert "emailDocument" not in email["design"]
        assert email["subject"] == "Old subject"
        mock_render.assert_called_once()

    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_document_written_by_an_agent_saves_rendered_and_takes_document_and_graph_edits(self, _renderer):
        action = _email_action()
        value = action["config"]["inputs"]["email"]["value"]
        del value["html"], value["text"]
        value["design"] = {"emailDocument": {"doc": AGENT_DOC}}
        create = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {
                "name": "Agent flow",
                "status": "draft",
                "actions": [_trigger_action(), action],
                "edges": [{"from": "trigger_node", "to": "email_1", "type": "continue"}],
            },
        )
        assert create.status_code == 201, create.json()
        flow_id = create.json()["id"]
        stored = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        rendered = fake_render_email_document(AGENT_DOC)
        assert (stored["html"], stored["text"], stored["design"]) == (rendered.html, rendered.text, rendered.design)

        response = self._patch_email(flow_id, {"operations": [{"op": "remove_node", "path": [0]}]})

        assert response.status_code == 200, response.json()
        edited = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        expected = fake_render_email_document({**AGENT_DOC, "content": AGENT_DOC["content"][1:]})
        assert (edited["html"], edited["text"], edited["design"]) == (expected.html, expected.text, expected.design)

        new_doc = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Bye"}]}]}
        graph = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {
                "operations": [
                    {
                        "op": "update_action",
                        "id": "email_1",
                        "patch": {
                            "config": {
                                "inputs": {
                                    "email": {
                                        "value": {"html": edited["html"], "design": {"emailDocument": {"doc": new_doc}}}
                                    }
                                }
                            }
                        },
                    }
                ]
            },
        )

        assert graph.status_code == 200, graph.json()
        replaced = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        expected = fake_render_email_document(new_doc)
        assert (replaced["html"], replaced["text"], replaced["design"]) == (
            expected.html,
            expected.text,
            expected.design,
        )

        flow = HogFlow.objects.get(pk=flow_id)
        _stored_email_value(flow).update(html="", text="Plain text only")
        flow.save()
        actions = flow.actions
        del next(a for a in actions if a["id"] == "email_1")["config"]["inputs"]["email"]["value"]["html"]
        saved = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"actions": actions})

        assert saved.status_code == 200, saved.json()
        plain = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        assert (plain["html"], plain["text"]) == ("", "Plain text only")

        flow = HogFlow.objects.get(pk=flow_id)
        _stored_email_value(flow)["html"] = "<p>Edited in the old editor</p>"
        flow.save()
        resent = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {
                "operations": [
                    {
                        "op": "update_action",
                        "id": "email_1",
                        "patch": {
                            "config": {
                                "inputs": {
                                    "email": {
                                        "value": {"subject": "Changed", "design": {"emailDocument": {"doc": new_doc}}}
                                    }
                                }
                            }
                        },
                    }
                ]
            },
        )

        assert resent.status_code == 200, resent.json()
        kept = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        assert (kept["subject"], kept["html"]) == ("Changed", "<p>Edited in the old editor</p>")

    @parameterized.expand([("unchanged", None, 200), ("changed_while_rendering", "<p>Edited meanwhile</p>", 409)])
    def test_graph_edit_renders_documents_before_taking_the_workflow_lock(self, _name, concurrent_html, status):
        flow_id = self._create_flow()
        steps: list[str] = []
        new_doc = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Later"}]}]}

        def render(doc, **kwargs):
            steps.append("render")
            return fake_render_email_document(doc)

        def locked_write(**kwargs):
            steps.append("lock")
            if concurrent_html is not None:
                flow = HogFlow.objects.get(pk=flow_id)
                _stored_email_value(flow)["html"] = concurrent_html
                flow.save()
            return original_edit_workflow_content(**kwargs)

        patch_body = {"config": {"inputs": {"email": {"value": {"design": {"emailDocument": {"doc": new_doc}}}}}}}
        with (
            patch(EMAIL_DOCUMENT_RENDERER, side_effect=render),
            patch(f"{HOG_FLOW_VIEWS}.edit_workflow_content", side_effect=locked_write),
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
                {"operations": [{"op": "update_action", "id": "email_1", "patch": patch_body}]},
            )

        assert response.status_code == status, response.json()
        assert steps == ["render", "lock"]

    @parameterized.expand([(100, 200), (101, 400)])
    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_one_edit_takes_a_bounded_number_of_operations(self, count, status, _renderer):
        create = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {
                "name": "One document",
                "status": "draft",
                "actions": [_trigger_action(), _document_step("email_1", AGENT_DOC)],
                "edges": [{"from": "trigger_node", "to": "email_1", "type": "continue"}],
            },
        )
        assert create.status_code == 201, create.json()

        operation = {"op": "update_page", "patch": {"bodyWidth": 600}}
        response = self._patch_email(create.json()["id"], {"operations": [operation] * count})

        assert response.status_code == status, response.json()

    @parameterized.expand([("document_to_render", False, 429), ("saved_by_the_editor_with_html", True, 201)])
    def test_a_project_running_its_most_renders_refuses_only_saves_that_render(self, _name, with_html, status):
        step = _document_step("email_1", AGENT_DOC)
        if with_html:
            step["config"]["inputs"]["email"]["value"]["html"] = "<p>Hi</p>"
        slots = email_document._PROJECT_RENDER_LIMIT
        key = f"email_document:render:per-project:{self.team.id}"
        slots.redis_client.zadd(
            key, {f"running-{i}": time.time() + 60 for i in range(MAX_CONCURRENT_RENDERS_PER_PROJECT)}
        )
        self.addCleanup(slots.redis_client.delete, key)

        with patch.object(slots, "retry_timeout", 0):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows",
                {
                    "name": "One document",
                    "status": "draft",
                    "actions": [_trigger_action(), step],
                    "edges": [{"from": "trigger_node", "to": "email_1", "type": "continue"}],
                },
            )

        assert response.status_code == status, response.json()
        if status == 429:
            assert response.headers["Retry-After"] == str(email_document.RENDER_SLOT_RETRY_AFTER_SECONDS)
            assert not HogFlow.objects.filter(team=self.team).exists()

    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_a_document_edit_rendering_past_the_size_budget_is_refused(self, _renderer):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {
                "name": "One document",
                "status": "draft",
                "actions": [_trigger_action(), _document_step("email_1", AGENT_DOC)],
                "edges": [{"from": "trigger_node", "to": "email_1", "type": "continue"}],
            },
        )
        assert response.status_code == 201, response.json()

        with patch(f"{HOG_FLOW_VIEWS}.MAX_RENDERED_EMAIL_BYTES_PER_SAVE", 10):
            edit = self._patch_email(response.json()["id"], {"operations": [{"op": "remove_node", "path": [0]}]})

        assert edit.status_code == 400, edit.json()

    @patch(f"{HOG_FLOW_VIEWS}.MAX_RENDERED_EMAIL_BYTES_PER_SAVE", 10_000)
    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_reused_renders_count_against_the_saves_size_budget(self, _renderer):
        actions = [_document_step(f"email_{index}", AGENT_DOC) for index in range(30)]
        edges = [{"from": "trigger_node", "to": "email_0", "type": "continue"}]
        edges += [{"from": f"email_{i}", "to": f"email_{i + 1}", "type": "continue"} for i in range(len(actions) - 1)]

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Reused documents", "status": "draft", "actions": [_trigger_action(), *actions], "edges": edges},
        )

        assert response.status_code == 400, response.json()
        assert _renderer.call_count == 1

    @parameterized.expand([("distinct", True, 400, 0), ("identical", False, 201, 1)])
    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_one_save_renders_a_bounded_number_of_documents(self, _name, distinct, status, renders, _renderer):
        actions = [
            _document_step(
                f"email_{index}",
                {**AGENT_DOC, "content": cast(list, AGENT_DOC["content"])[:1] * (index + 1)} if distinct else AGENT_DOC,
            )
            for index in range(MAX_EMAIL_DOCUMENT_RENDERS_PER_SAVE + 1)
        ]
        edges = [{"from": "trigger_node", "to": "email_0", "type": "continue"}]
        edges += [{"from": f"email_{i}", "to": f"email_{i + 1}", "type": "continue"} for i in range(len(actions) - 1)]

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Many documents", "status": "draft", "actions": [_trigger_action(), *actions], "edges": edges},
        )

        assert response.status_code == status, response.json()
        assert _renderer.call_count == renders

    @patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
    def test_plain_text_email_saved_by_the_editor_stays_plain_text(self, _renderer):
        action = _email_action()
        value = action["config"]["inputs"]["email"]["value"]
        value["html"] = ""
        value["design"] = fake_render_email_document(AGENT_DOC).design
        create = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {
                "name": "Plain text flow",
                "status": "draft",
                "actions": [_trigger_action(), action],
                "edges": [{"from": "trigger_node", "to": "email_1", "type": "continue"}],
            },
        )

        assert create.status_code == 201, create.json()
        stored = _stored_email_value(HogFlow.objects.get(pk=create.json()["id"]))
        assert (stored["html"], stored["text"]) == ("", "Hello")

    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_email_patch_merges_fields_without_rerendering(self, mock_render):
        flow_id = self._create_flow()
        response = self._patch_email(
            flow_id, {"email_patch": {"subject": "New subject", "preheader": None, "text": "New text"}}
        )
        assert response.status_code == 200, response.json()

        email = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        assert email["subject"] == "New subject"
        assert email["text"] == "New text"
        # A null leaf deletes the key, mirroring the design ops' merge semantics.
        assert "preheader" not in email
        # No design change, so the stored html must be preserved, not re-rendered.
        assert email["html"] == "<p>Hello</p>"
        mock_render.assert_not_called()

    @parameterized.expand(
        [
            ("design", {"design": {"body": {}}}),
            ("html", {"html": "<p>injected</p>"}),
        ]
    )
    def test_email_patch_rejects_derived_keys(self, _name, patch_body):
        flow_id = self._create_flow()
        response = self._patch_email(flow_id, {"email_patch": patch_body})
        assert response.status_code == 400, response.json()
        assert "email_patch" in str(response.json())

    def test_requires_operations_or_email_patch(self):
        flow_id = self._create_flow()
        response = self._patch_email(flow_id, {})
        assert response.status_code == 400, response.json()

    def test_unknown_action_id_rejected(self):
        flow_id = self._create_flow()
        response = self._patch_email(flow_id, {"email_patch": {"subject": "x"}}, action_id="ghost")
        assert response.status_code == 400, response.json()
        assert "ghost" in str(response.json())

    def test_non_email_action_rejected(self):
        flow_id = self._create_flow()
        response = self._patch_email(flow_id, {"email_patch": {"subject": "x"}}, action_id="action_1")
        assert response.status_code == 400, response.json()
        assert "email" in str(response.json())

    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_operations_without_design_rejected(self, _mock_render):
        flow_id = self._create_flow(with_design=False)
        # New saves auto-wrap html into a design; strip it to simulate a row saved before that,
        # which design operations must still reject rather than partially apply.
        flow = HogFlow.objects.get(id=flow_id)
        for flow_action in flow.actions:
            if flow_action["id"] == "email_1":
                flow_action["config"]["inputs"]["email"]["value"].pop("design", None)
        flow.save(update_fields=["actions"])
        response = self._patch_email(
            flow_id,
            {"operations": [{"op": "update_content", "id": "text_1", "patch": {"values": {"text": "x"}}}]},
        )
        assert response.status_code == 400, response.json()
        assert "design" in str(response.json())

    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_unknown_content_id_rejected_without_partial_write(self, _mock_render):
        flow_id = self._create_flow()
        response = self._patch_email(
            flow_id,
            {
                "operations": [{"op": "update_content", "id": "nope", "patch": {"values": {"text": "x"}}}],
                "email_patch": {"subject": "New subject"},
            },
        )
        assert response.status_code == 400, response.json()
        # Atomicity: the rejected batch leaves the stored email untouched, including the merge half.
        email = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        assert email["subject"] == "Old subject"

    @patch(RENDER_PATH, side_effect=UnlayerRenderError("render exploded"))
    def test_render_failure_rejected_without_partial_write(self, _mock_render):
        flow_id = self._create_flow()
        response = self._patch_email(
            flow_id,
            {"operations": [{"op": "update_content", "id": "text_1", "patch": {"values": {"text": "x"}}}]},
        )
        assert response.status_code == 400, response.json()
        email = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        assert email["html"] == "<p>Hello</p>"
        assert email["design"]["body"]["rows"][0]["columns"][0]["contents"][0]["values"]["text"] == "<p>Hello</p>"

    def test_design_moved_between_render_and_lock_rejected_with_409(self):
        flow_id = self._create_flow()

        def concurrent_edit_lands_during_render(design: dict) -> str:
            # Stand in for another writer committing between the pre-lock render and the locked
            # apply: the render call is the last thing that runs before the transaction opens.
            flow = HogFlow.objects.get(pk=flow_id)
            email = next(a for a in flow.actions if a["id"] == "email_1")
            text_block = email["config"]["inputs"]["email"]["value"]["design"]["body"]["rows"][0]["columns"][0][
                "contents"
            ][0]
            text_block["values"]["text"] = "<p>Concurrent copy</p>"
            HogFlow.objects.filter(pk=flow_id).update(actions=flow.actions)
            return RENDERED_HTML

        with patch(RENDER_PATH, side_effect=concurrent_edit_lands_during_render):
            response = self._patch_email(
                flow_id,
                {"operations": [{"op": "update_content", "id": "text_1", "patch": {"values": {"text": "<p>New</p>"}}}]},
            )

        assert response.status_code == 409, response.json()
        email = _stored_email_value(HogFlow.objects.get(pk=flow_id))
        # The concurrent edit survives, and the stale pre-rendered html never lands.
        assert (
            email["design"]["body"]["rows"][0]["columns"][0]["contents"][0]["values"]["text"]
            == "<p>Concurrent copy</p>"
        )
        assert email["html"] == "<p>Hello</p>"

    # ── Draft routing (mirrors the /graph endpoint's contract) ────────

    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_mcp_patch_on_active_flow_lands_in_draft(self, _mock_render):
        flow_id = self._create_flow(status="active")
        live_actions_before = HogFlow.objects.get(pk=flow_id).actions

        response = self._patch_email(flow_id, {"email_patch": {"subject": "Draft subject"}})
        assert response.status_code == 200, response.json()

        flow = HogFlow.objects.get(pk=flow_id)
        assert flow.actions == live_actions_before
        assert flow.draft is not None
        assert _stored_email_value(flow, from_draft=True)["subject"] == "Draft subject"
        assert response.json()["draft"] is not None

    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_mcp_patch_composes_on_existing_draft(self, _mock_render):
        # A graph patch stages a draft first; the email patch must apply on that draft, not reset it.
        flow_id = self._create_flow(status="active")
        graph = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "update_action", "id": "email_1", "patch": {"name": "Renamed step"}}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        assert graph.status_code == 200, graph.json()

        response = self._patch_email(flow_id, {"email_patch": {"subject": "Draft subject"}})
        assert response.status_code == 200, response.json()

        flow = HogFlow.objects.get(pk=flow_id)
        assert flow.draft is not None
        draft_action = next(a for a in flow.draft["actions"] if a["id"] == "email_1")
        assert draft_action["name"] == "Renamed step"
        assert draft_action["config"]["inputs"]["email"]["value"]["subject"] == "Draft subject"

    @parameterized.expand([("active", False), ("disabled", True)])
    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_design_ops_compose_on_a_drafted_design(self, _name, disabled, _mock_render):
        # Two consecutive draft design edits: the second must render against the draft's design,
        # not the live one, or the apply reads it as a concurrent edit and conflicts.
        flow_id = self._create_flow(status="active")
        if disabled:
            response = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": "draft"})
            assert response.status_code == 200, response.json()

        ops = [{"op": "update_content", "id": "text_1", "patch": {"values": {"text": "<p>First</p>"}}}]
        first = self._patch_email(flow_id, {"operations": ops})
        assert first.status_code == 200, first.json()

        ops[0]["patch"] = {"values": {"text": "<p>Second</p>"}}
        second = self._patch_email(flow_id, {"operations": ops})
        assert second.status_code == 200, second.json()

        email = _stored_email_value(HogFlow.objects.get(pk=flow_id), from_draft=True)
        assert email["design"]["body"]["rows"][0]["columns"][0]["contents"][0]["values"]["text"] == "<p>Second</p>"

    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_stale_base_updated_at_rejected_with_409(self, _mock_render):
        flow_id = self._create_flow(status="active")
        first = self._patch_email(flow_id, {"email_patch": {"subject": "First"}})
        assert first.status_code == 200, first.json()

        response = self._patch_email(
            flow_id,
            {"email_patch": {"subject": "Second"}, "base_updated_at": "2020-01-01T00:00:00Z"},
        )
        assert response.status_code == 409, response.json()

    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_web_patch_on_active_flow_applies_live_and_bumps_revision(self, _mock_render):
        flow_id = self._create_flow(status="active")

        response = self._patch_email(flow_id, {"email_patch": {"subject": "Live subject"}}, mcp=False)
        assert response.status_code == 200, response.json()

        flow = HogFlow.objects.get(pk=flow_id)
        assert flow.draft is None
        assert _stored_email_value(flow)["subject"] == "Live subject"
        # A live content change must land in the revision history so it can be rolled back to.
        latest = HogFlowRevision.objects.for_team(self.team.id).filter(hog_flow_id=flow_id).order_by("-version").first()
        assert latest is not None
        latest_email = next(a for a in latest.content["actions"] if a["id"] == "email_1")
        assert latest_email["config"]["inputs"]["email"]["value"]["subject"] == "Live subject"


class TestHogFlowEmailTemplateReference(APIBaseTest):
    def setUp(self):
        super().setUp()
        sync_template_to_db(_email_function_template())

    def _create_library_template(self, html: str = "<p>Library html</p>", deleted: bool = False) -> UUID:
        content = {
            "templating": "liquid",
            "email": {
                "subject": "Library subject",
                "text": "Library text",
                "html": html,
                "design": _design(),
            },
        }
        return create_message_template_for_test(team_id=self.team.id, name="Welcome", content=content, deleted=deleted)

    def _post_flow(self, email_config: dict, mcp: bool = True):
        flow = {
            "name": "Referenced Email Flow",
            "actions": [
                _trigger_action(),
                {"id": "email_1", "name": "Email step", "type": "function_email", "config": email_config},
            ],
            "edges": [{"from": "trigger_node", "to": "email_1", "type": "continue"}],
        }
        url = f"/api/projects/{self.team.id}/hog_flows"
        if mcp:
            return self.client.post(url, flow, HTTP_X_POSTHOG_CLIENT="mcp")
        return self.client.post(url, flow)

    @patch(RENDER_PATH, return_value=RENDERED_HTML)
    def test_template_uuid_materializes_body_at_create_and_step_is_patchable(self, _mock_render):
        # The incremental authoring path: reference a saved template plus the two step-level
        # keys, get a complete email step, then iterate with the surgical patch endpoint —
        # previously the whole email object had to be authored in a single graph operation.
        template_id = self._create_library_template()
        response = self._post_flow(
            {
                "template_id": "template-email",
                "template_uuid": str(template_id),
                "inputs": {"email": {"value": {"from": "noreply@example.com", "to": "{{ person.properties.email }}"}}},
            }
        )

        assert response.status_code == 201, response.json()
        flow = HogFlow.objects.get(pk=response.json()["id"])
        stored = _stored_email_value(flow)
        assert stored["subject"] == "Library subject"
        assert stored["html"] == "<p>Library html</p>"
        assert stored["design"] == _design()
        assert stored["from"] == "noreply@example.com"
        config = next(a for a in flow.actions if a["id"] == "email_1")["config"]
        assert config["template_uuid"] == str(template_id)

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow.pk}/actions/email_1/email",
            {"email_patch": {"subject": "Patched subject"}},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        assert patch_response.status_code == 200, patch_response.json()

    def test_uuid_in_template_id_is_coerced_and_then_materialized(self):
        # The dominant authoring mistake puts the library UUID in template_id. The fixed-id
        # coercion moves it into template_uuid; materialization must run after that move so
        # the mistaken-but-resolvable reference still produces a complete step in one save.
        template_id = self._create_library_template()
        response = self._post_flow(
            {
                "template_id": str(template_id),
                "inputs": {"email": {"value": {"from": "noreply@example.com", "to": "{{ person.properties.email }}"}}},
            }
        )

        assert response.status_code == 201, response.json()
        config = next(a for a in HogFlow.objects.get(pk=response.json()["id"]).actions if a["id"] == "email_1")[
            "config"
        ]
        assert config["template_id"] == "template-email"
        assert config["template_uuid"] == str(template_id)
        assert config["inputs"]["email"]["value"]["subject"] == "Library subject"

    def test_falsy_body_placeholders_do_not_clobber_template_content(self):
        # Agents emit explicit null/empty placeholders for fields they aren't setting. The
        # materialization decision ignores falsy body keys, so the merge must too - otherwise
        # a subject: null placeholder erases the template's subject it just resolved.
        template_id = self._create_library_template()
        response = self._post_flow(
            {
                "template_id": "template-email",
                "template_uuid": str(template_id),
                "inputs": {
                    "email": {
                        "value": {
                            "from": "noreply@example.com",
                            "to": "{{ person.properties.email }}",
                            "subject": None,
                            "html": "",
                        }
                    }
                },
            }
        )

        assert response.status_code == 201, response.json()
        stored = _stored_email_value(HogFlow.objects.get(pk=response.json()["id"]))
        assert stored["subject"] == "Library subject"
        assert stored["html"] == "<p>Library html</p>"

    def test_caller_authored_body_wins_over_template_reference(self):
        # Any caller-supplied body key means the caller owns the whole body; merging template
        # content underneath it would mix two different emails.
        template_id = self._create_library_template()
        response = self._post_flow(
            {
                "template_id": "template-email",
                "template_uuid": str(template_id),
                "inputs": {
                    "email": {
                        "value": {
                            "from": "noreply@example.com",
                            "to": "{{ person.properties.email }}",
                            "subject": "Caller subject",
                            "html": "<p>Caller html</p>",
                        }
                    }
                },
            }
        )

        assert response.status_code == 201, response.json()
        stored = _stored_email_value(HogFlow.objects.get(pk=response.json()["id"]))
        assert stored["subject"] == "Caller subject"
        # The stored design wraps the caller's html - the library template's design must not leak in
        contents = stored["design"]["body"]["rows"][0]["columns"][0]["contents"]
        assert contents[0]["values"]["html"] == "<p>Caller html</p>"

    def test_unresolvable_template_uuid_is_rejected_on_strict_save(self):
        deleted = self._create_library_template(deleted=True)
        for _name, template_uuid in [
            ("unknown", "0199aabb-ccdd-0000-1122-334455667788"),
            ("deleted", str(deleted)),
            ("malformed", "not-a-uuid"),
        ]:
            response = self._post_flow(
                {
                    "template_id": "template-email",
                    "template_uuid": template_uuid,
                    "inputs": {"email": {"value": {"from": "a@b.com", "to": "c@d.com"}}},
                }
            )
            assert response.status_code == 400, (_name, response.json())
            assert "workflows-list-email-templates" in response.json()["detail"], (_name, response.json())

    def test_template_reference_still_requires_from_and_to(self):
        # The template supplies only the body; the step-level keys stay the caller's job and
        # the validator names exactly what's left to add.
        template_id = self._create_library_template()
        response = self._post_flow({"template_id": "template-email", "template_uuid": str(template_id)})

        assert response.status_code == 400, response.json()
        assert "'from'" in response.json()["detail"], response.json()

    def test_lenient_web_save_skips_unresolvable_template_reference(self):
        # Web drafts (and internal re-saves) stay storable mid-edit: a dangling reference is
        # only an error on the strict programmatic path.
        response = self._post_flow(
            {"template_id": "template-email", "template_uuid": "0199aabb-ccdd-0000-1122-334455667788", "inputs": {}},
            mcp=False,
        )
        assert response.status_code == 201, response.json()

    def test_materialized_template_content_is_capped_per_save(self):
        # Each body-less reference expands server-side, so without a cumulative cap a small
        # request with many steps referencing one large template amplifies into an oversized
        # write. Each step here is under the cap on its own; only the running total crosses it.
        template_id = self._create_library_template(html="<p>" + "x" * 5000 + "</p>")
        email_config = {
            "template_id": "template-email",
            "template_uuid": str(template_id),
            "inputs": {"email": {"value": {"from": "a@b.com", "to": "c@d.com"}}},
        }
        flow = {
            "name": "Amplified Flow",
            "actions": [
                _trigger_action(),
                *(
                    {"id": f"email_{i}", "name": f"Email step {i}", "type": "function_email", "config": email_config}
                    for i in range(3)
                ),
            ],
            "edges": [
                {"from": "trigger_node", "to": "email_0", "type": "continue"},
                {"from": "email_0", "to": "email_1", "type": "continue"},
                {"from": "email_1", "to": "email_2", "type": "continue"},
            ],
        }

        with patch(
            "products.workflows.backend.presentation.views.hog_flow.MATERIALIZED_TEMPLATE_CONTENT_MAX_BYTES",
            8000,
        ):
            response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", flow, HTTP_X_POSTHOG_CLIENT="mcp")

        assert response.status_code == 400, response.json()
        assert "author the email bodies inline" in response.json()["detail"], response.json()


def _document_step(step_id: str, doc: dict) -> dict:
    action = _email_action()
    action["id"] = step_id
    value = action["config"]["inputs"]["email"]["value"]
    del value["html"], value["text"]
    value["design"] = {"emailDocument": {"doc": doc}}
    return action


@patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
class TestPrerenderEmailDocuments(SimpleTestCase):
    def test_identical_documents_render_once(self, renderer) -> None:
        steps = [_document_step(f"email_{i}", AGENT_DOC) for i in range(MAX_EMAIL_DOCUMENT_RENDERS_PER_SAVE + 5)]

        assert len(_prerender_email_documents(None, steps, from_draft=False, team_id=1)) == 1
        assert renderer.call_count == 1

    def test_renders_stop_once_the_saves_time_budget_is_spent(self, renderer) -> None:
        with patch(f"{HOG_FLOW_VIEWS}.EMAIL_RENDER_SECONDS_PER_SAVE", -1):
            with self.assertRaises(serializers.ValidationError):
                _prerender_email_documents(None, [_document_step("email_1", AGENT_DOC)], from_draft=False, team_id=1)
        renderer.assert_not_called()

    def test_prerenders_stop_once_their_size_budget_is_spent(self, renderer) -> None:
        steps = [
            _document_step(f"email_{i}", {**AGENT_DOC, "content": cast(list, AGENT_DOC["content"])[:1] * (i + 1)})
            for i in range(3)
        ]
        with patch(f"{HOG_FLOW_VIEWS}.MAX_RENDERED_EMAIL_BYTES_PER_SAVE", 10):
            with self.assertRaises(serializers.ValidationError):
                _prerender_email_documents(None, steps, from_draft=False, team_id=1)
        assert renderer.call_count == 1

    def test_a_template_email_step_with_malformed_inputs_is_skipped(self, renderer) -> None:
        step = {"id": "email_1", "type": "function", "config": {"template_id": "template-email", "inputs": "x"}}

        assert _prerender_email_documents(None, [step], from_draft=False, team_id=1) == {}
        renderer.assert_not_called()

    def test_a_function_step_running_the_email_template_is_rendered(self, renderer) -> None:
        step = _document_step("email_1", AGENT_DOC)
        step["type"] = "function"

        ((rendered, _size),) = _prerender_email_documents(None, [step], from_draft=False, team_id=1).values()
        assert rendered["html"] == fake_render_email_document(AGENT_DOC).html

    def test_a_stored_step_with_malformed_inputs_has_no_stored_sender(self, _renderer) -> None:
        workflow = SimpleNamespace(actions=[{"id": "email_1", "config": {"inputs": "x"}}], draft=None)

        assert _existing_email_from_by_action(cast(Any, workflow)) == {}

    def test_a_step_id_that_is_not_a_string_is_rendered_without_a_stored_email(self, renderer) -> None:
        step = _document_step("email_1", AGENT_DOC)
        step["id"] = ["not", "an", "id"]
        workflow = SimpleNamespace(actions=[_email_action(), {**_email_action(), "id": ["x"]}], draft=None)

        assert len(_prerender_email_documents(workflow, [step], from_draft=False, team_id=1)) == 1

    def test_too_many_documents_are_refused_before_rendering_past_the_cap(self, renderer) -> None:
        steps = [
            _document_step(f"email_{i}", {**AGENT_DOC, "content": cast(list, AGENT_DOC["content"])[:1] * (i + 1)})
            for i in range(MAX_EMAIL_DOCUMENT_RENDERS_PER_SAVE + 1)
        ]

        with self.assertRaises(serializers.ValidationError):
            _prerender_email_documents(None, steps, from_draft=False, team_id=1)
        renderer.assert_not_called()

    def test_a_document_too_deep_to_copy_is_refused_before_rendering(self, renderer) -> None:
        node: dict = {"type": "text", "text": "deep"}
        for _ in range(400):
            node = {"type": "blockquote", "content": [node]}

        with self.assertRaises(serializers.ValidationError):
            _prerender_email_documents(
                None, [_document_step("email_1", {"type": "doc", "content": [node]})], from_draft=False, team_id=1
            )
        renderer.assert_not_called()

    def test_the_stored_email_comes_from_the_version_the_write_lands_on(self, _renderer) -> None:
        live, staged = _email_action(), _email_action()
        staged["config"]["inputs"]["email"]["value"]["subject"] = "Staged"
        workflow = SimpleNamespace(actions=[live], draft={"actions": [staged]})

        assert (
            _stored_action_email_value(workflow, "email_1", from_draft=False)
            == live["config"]["inputs"]["email"]["value"]
        )
        staged_value = _stored_action_email_value(workflow, "email_1", from_draft=True)
        assert staged_value is not None and staged_value["subject"] == "Staged"
        malformed = SimpleNamespace(actions=[{"id": "email_1", "config": {"inputs": "x"}}], draft=None)
        assert _stored_action_email_value(malformed, "email_1", from_draft=False) is None


class TestHogFlowActionEmailUpdateSerializer(SimpleTestCase):
    def test_too_many_operations_are_refused_before_each_one_is_validated(self) -> None:
        serializer = HogFlowActionEmailUpdateSerializer(data={"operations": [{"op": "unknown"}] * 101})

        assert not serializer.is_valid()
        assert [error.code for error in serializer.errors["operations"]] == ["max_length"]
