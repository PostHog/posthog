import json
import threading
from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest, NonAtomicAPIBaseTest
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.test import override_settings

import responses
from parameterized import parameterized
from structlog.testing import capture_logs

from posthog.integrations import IntegrationManager
from posthog.models.integration import Integration
from posthog.models.team import Team
from posthog.models.user import User
from posthog.utils import absolute_uri

from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.cdp.backend.test.liquid_validate_fake import BROKEN_LIQUID, broken_liquid_error, fake_liquid_validate_api
from products.messaging.backend.facade.testing import create_message_category_for_test, create_message_template_for_test
from products.workflows.backend.facade.api import set_default_email_sender_if_unset
from products.workflows.backend.facade.sandbox_email import SANDBOX_SENDER_ADOPTION_FLAG, provision_sandbox_sender
from products.workflows.backend.facade.writes import update_workflow
from products.workflows.backend.models import SandboxSenderOrganizationBlock
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow

from common.hogvm.python.execute import execute_bytecode

SANDBOX_STEP_ID = "action_email_sandbox_1"
OWN_EMAIL_STEP_ID = "action_function_email_1"


def _runtime(enabled: bool):
    return override_settings(WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED=enabled)


def _flag(enabled: bool):
    return patch(
        "posthoganalytics.feature_enabled",
        side_effect=lambda key, *_args, **_kwargs: enabled and key == SANDBOX_SENDER_ADOPTION_FLAG,
    )


_SWITCH = "switch those steps to a verified sender"
_REPLACE = (
    "replace each one with a new Liquid email step on a verified sender, as a step written in Hog can't switch senders"
)
_SWITCH_AND_REPLACE = (
    "switch the steps written in Liquid to a verified sender, and replace each step written in Hog "
    "with a new Liquid email step on that sender"
)


def _trigger() -> dict[str, Any]:
    return {
        "id": "trigger_node",
        "name": "trigger",
        "type": "trigger",
        "config": {
            "type": "event",
            "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
        },
    }


def _sandbox_step(subject: str = "Hello", templating: str = "liquid") -> dict[str, Any]:
    return {
        "id": SANDBOX_STEP_ID,
        "name": "Email",
        "type": "email_sandbox",
        "config": {
            "message_category_type": "marketing",
            "inputs": {
                "email": {
                    "templating": templating,
                    "value": {
                        "to": {"email": "{{ person.properties.email }}", "name": ""},
                        "subject": subject,
                        "text": "Hello from our workflow.",
                        "html": "",
                        "design": {},
                    },
                }
            },
        },
    }


def _hog_sandbox_step(subject: str = "Hello", text: str = "Hello from our workflow.") -> dict[str, Any]:
    step = _sandbox_step(subject)
    email = step["config"]["inputs"]["email"]
    email["templating"] = "hog"
    email["value"].update(to={"email": "{person.properties.email}", "name": ""}, text=text)
    return step


def _stored_email(flow_id: str) -> dict[str, Any]:
    return HogFlow.objects.get(id=flow_id).actions[1]["config"]["inputs"]["email"]


def _render(compiled: Any, globals: dict[str, Any]) -> Any:
    if isinstance(compiled, dict):
        return {key: _render(field, globals) for key, field in compiled.items()}
    return execute_bytecode(compiled, globals).result


def _own_email_step(sender_id: int | None, step_id: str = OWN_EMAIL_STEP_ID, **value: Any) -> dict[str, Any]:
    return {
        "id": step_id,
        "name": "Email",
        "type": "function_email",
        "config": {
            "template_id": "template-email",
            "inputs": {
                "email": {
                    "templating": "liquid",
                    "value": {
                        "to": {"email": "{{ person.properties.email }}", "name": ""},
                        "from": {"integrationId": sender_id},
                        "subject": "Hello",
                        "text": "Hello",
                        "html": "",
                        **value,
                    },
                }
            },
        },
    }


def _email_function_template() -> dict:
    template = deepcopy(MOCK_NODE_TEMPLATES[0])
    template["id"] = "template-email"
    template["name"] = "Email"
    template["inputs_schema"] = [
        {"key": "email", "type": "native_email", "label": "Email", "required": True, "templating": "liquid"}
    ]
    return template


def _flow(step: dict[str, Any], status: str = "draft", **extra: Any) -> dict[str, Any]:
    return {
        "name": "Sandbox flow",
        "status": status,
        "actions": [_trigger(), step],
        "edges": [{"from": "trigger_node", "to": step["id"], "type": "continue"}],
        **extra,
    }


class TestSandboxEmailSteps(APIBaseTest):
    def _url(self, flow_id: str = "") -> str:
        return f"/api/projects/{self.team.id}/hog_flows" + (f"/{flow_id}" if flow_id else "")

    @parameterized.expand(
        [
            ("flag_on_active", True, True, "active", 201),
            ("flag_on_draft_while_runtime_off", True, False, "draft", 201),
            ("flag_off", False, True, "active", 400),
        ]
    )
    def test_a_new_sandbox_step_needs_the_adoption_flag(
        self, _name: str, enabled: bool, runtime: bool, status: str, expected: int
    ) -> None:
        with _flag(enabled), _runtime(runtime):
            response = self.client.post(self._url(), _flow(_sandbox_step(), status=status), format="json")

        assert response.status_code == expected, response.json()
        if enabled:
            flow = HogFlow.objects.get(id=response.json()["id"])
            assert flow.status == status
            assert flow.actions[1]["type"] == "email_sandbox"
        else:
            assert "PostHog test sender isn't available" in response.json()["detail"]

    def test_a_saved_hog_step_sends_its_own_template_not_client_bytecode(self) -> None:
        with _flag(True), _runtime(True):
            forged_source = self.client.post(
                self._url(), _flow(_hog_sandbox_step(subject="Forged", text="Forged text")), format="json"
            )
            forged_email = _stored_email(forged_source.json()["id"])
            step = _hog_sandbox_step()
            step["config"]["inputs"]["email"].update(
                {key: forged_email[key] for key in ("bytecode", "input_deps", "bytecode_contract")}
            )
            response = self.client.post(self._url(), _flow(step, status="active"), format="json")

        assert response.status_code == 201, response.json()
        rendered = _render(
            _stored_email(response.json()["id"])["bytecode"], {"person": {"properties": {"email": "ada@example.com"}}}
        )
        assert (rendered["subject"], rendered["text"]) == ("Hello", "Hello from our workflow.")

    def test_a_hog_step_reads_workflow_variables(self) -> None:
        with _flag(True), _runtime(True):
            response = self.client.post(
                self._url(), _flow(_hog_sandbox_step(text="Order {variables.order_id}"), status="active"), format="json"
            )

        assert response.status_code == 201, response.json()

    def test_liquid_validation_applies_to_active_activation_and_publish_of_sandbox_email_steps(self) -> None:
        broken_step = _sandbox_step(subject=f"Hi {BROKEN_LIQUID}")
        valid_with_broken_design = _sandbox_step(subject="Hi {{ person.name }}")
        valid_with_broken_design["config"]["inputs"]["email"]["value"]["design"] = {"raw": BROKEN_LIQUID}

        with _flag(True), _runtime(True), fake_liquid_validate_api() as api:
            active_broken = self.client.post(self._url(), _flow(broken_step, status="active"), format="json")
            assert active_broken.status_code == 400, active_broken.json()
            assert broken_liquid_error("subject", col=4) in active_broken.json()["detail"]

            active_design_only = self.client.post(
                self._url(), _flow(valid_with_broken_design, status="active"), format="json"
            )
            assert active_design_only.status_code == 201, active_design_only.json()
            assert "design" not in api.received[-1].values["email"]

            draft_broken = self.client.post(self._url(), _flow(broken_step, status="draft"), format="json")
            assert draft_broken.status_code == 201, draft_broken.json()
            calls_before_activate = len(api.received)

            activated = self.client.patch(
                f"{self._url()}/{draft_broken.json()['id']}", {"status": "active"}, format="json"
            )
            assert activated.status_code == 400, activated.json()
            assert broken_liquid_error("subject", col=4) in activated.json()["detail"]
            assert len(api.received) == calls_before_activate + 1

            staged = self.client.patch(
                f"{self._url()}/{active_design_only.json()['id']}",
                {"actions": [_trigger(), broken_step], "stage_draft": True},
                format="json",
            )
            assert staged.status_code == 200, staged.json()
            calls_before_publish = len(api.received)

            with patch(
                "products.workflows.backend.presentation.views.hog_flow.get_hog_flow_in_flight_count",
                side_effect=Exception("down"),
            ):
                token = self.client.post(
                    f"{self._url()}/{active_design_only.json()['id']}/publish", {}, format="json"
                ).json()["confirm_token"]
            published = self.client.post(
                f"{self._url()}/{active_design_only.json()['id']}/publish",
                {"confirm": True, "confirm_token": token},
                format="json",
            )
            assert published.status_code == 400, published.json()
            assert broken_liquid_error("subject", col=4) in published.json()["detail"]
            assert len(api.received) == calls_before_publish + 1

    def test_live_edit_renaming_another_step_does_not_reject_unchanged_legacy_sandbox_email(self) -> None:
        broken_step = _sandbox_step(subject=f"Hi {BROKEN_LIQUID}")
        legacy_flow = HogFlow.objects.create(
            team=self.team,
            name="Legacy active sandbox flow",
            status=HogFlow.State.ACTIVE,
            actions=[_trigger(), broken_step],
            edges=[{"from": "trigger_node", "to": SANDBOX_STEP_ID, "type": "continue"}],
        )
        renamed_trigger = _trigger()
        renamed_trigger["name"] = "Renamed trigger"
        design_only_edit = deepcopy(broken_step)
        design_only_edit["config"]["inputs"]["email"]["value"]["design"] = {"updated": True}

        with _flag(True), _runtime(True), fake_liquid_validate_api() as api:
            response = self.client.patch(
                f"{self._url()}/{legacy_flow.id}",
                {"actions": [renamed_trigger, design_only_edit]},
                format="json",
            )

        assert response.status_code == 200, response.json()
        assert api.received == []

    def _try_to_run(self, path: str):
        if path == "create_active":
            return self.client.post(self._url(), _flow(_sandbox_step(), status="active"), format="json")
        if path == "test_run_new_workflow":
            return self.client.post(
                f"{self._url('new')}/invocations",
                {
                    "configuration": _flow(_sandbox_step()),
                    "globals": {"event": {"event": "$pageview", "properties": {}}},
                },
                format="json",
            )
        sandbox_flow = _flow(_sandbox_step())
        staged = path == "publish_staged_draft"
        flow = HogFlow.objects.create(
            team=self.team,
            name="Sandbox flow",
            status="active" if staged else "draft",
            actions=[_trigger()] if staged else sandbox_flow["actions"],
            edges=[] if staged else sandbox_flow["edges"],
            draft={"actions": sandbox_flow["actions"], "edges": sandbox_flow["edges"]} if staged else None,
        )
        if path == "activate_draft":
            return self.client.patch(self._url(str(flow.id)), {"status": "active"}, format="json")
        if path == "test_run_saved_workflow":
            return self.client.post(
                f"{self._url(str(flow.id))}/invocations",
                {"globals": {"event": {"event": "$pageview", "properties": {}}}},
                format="json",
            )
        return self._publish(flow)

    def _publish(self, flow: HogFlow) -> Any:
        with responses.RequestsMock(assert_all_requests_are_fired=False) as cdp:
            cdp.get(
                f"{settings.CDP_API_URL}/api/projects/{self.team.id}/hog_flows/{flow.id}/in_flight_count",
                json={"count": 0},
            )
            preview = self.client.post(f"{self._url(str(flow.id))}/publish", {}, format="json")
            return self.client.post(
                f"{self._url(str(flow.id))}/publish",
                {"confirm": True, "confirm_token": preview.json()["confirm_token"]},
                format="json",
            )

    @parameterized.expand(
        [
            ("create_active",),
            ("activate_draft",),
            ("publish_staged_draft",),
            ("test_run_new_workflow",),
            ("test_run_saved_workflow",),
        ]
    )
    def test_a_sandbox_step_cannot_run_until_the_runtime_is_on(self, path: str) -> None:
        with _flag(True), _runtime(False):
            response = self._try_to_run(path)

        assert response.status_code == 400, response.json()
        assert "The PostHog test sender can't send from workflows yet" in response.json()["detail"]
        assert not HogFlow.objects.filter(status="active", actions__contains=[{"type": "email_sandbox"}]).exists()

    @parameterized.expand([("create_active",), ("activate_draft",), ("publish_staged_draft",)])
    def test_going_live_on_the_sandbox_sender_warns_the_caller(self, path: str) -> None:
        with _flag(True), _runtime(True):
            response = self._try_to_run(path)

        assert response.status_code in (200, 201), response.json()
        workflow = response.json().get("workflow", response.json())
        assert [warning["code"] for warning in workflow["warnings"]] == ["test_sender_live"]
        assert f"/project/{self.team.id}/workflows/channels/email/new" in workflow["warnings"][0]["message"]

    def test_publishing_a_draft_on_an_own_sender_clears_the_warning(self) -> None:
        sync_template_to_db(_email_function_template())
        sender = Integration.objects.create(
            team=self.team,
            kind="email",
            integration_id="mail.example.com",
            config={"domain": "mail.example.com", "provider": "ses", "verified": True},
        )
        live = _flow(_sandbox_step())
        staged = _flow(_own_email_step(sender_id=sender.id))
        flow = HogFlow.objects.create(
            team=self.team,
            name="Sandbox flow",
            status="active",
            actions=live["actions"],
            edges=live["edges"],
            draft={"actions": staged["actions"], "edges": staged["edges"]},
        )

        with _flag(True), _runtime(True):
            response = self._publish(flow)

        assert response.status_code == 200, response.json()
        assert response.json()["workflow"]["warnings"] == []

    @parameterized.expand(
        [
            ("live_on_the_sandbox_sender", "active", [_sandbox_step()], ["test_sender_live"], _SWITCH),
            (
                "live_on_both_senders",
                "active",
                [_own_email_step(sender_id=1), _sandbox_step()],
                ["test_sender_live"],
                _SWITCH,
            ),
            ("live_on_a_hog_sandbox_step", "active", [_sandbox_step(templating="hog")], ["test_sender_live"], _REPLACE),
            (
                "live_on_liquid_and_hog_sandbox_steps",
                "active",
                [_sandbox_step(), {**_sandbox_step(templating="hog"), "id": "action_email_sandbox_2"}],
                ["test_sender_live"],
                _SWITCH_AND_REPLACE,
            ),
            ("draft_on_the_sandbox_sender", "draft", [_sandbox_step()], [], None),
            ("live_on_an_own_sender", "active", [_own_email_step(sender_id=1)], [], None),
            (
                "live_on_an_own_sender_with_a_staged_test_sender_step",
                "active",
                [_own_email_step(sender_id=1)],
                [],
                None,
                [_sandbox_step()],
            ),
            (
                "live_on_the_sandbox_sender_with_a_staged_switch",
                "active",
                [_sandbox_step()],
                ["test_sender_live"],
                _SWITCH,
                [_own_email_step(sender_id=1)],
            ),
        ]
    )
    def test_a_stored_workflow_carries_its_warnings_in_detail_and_list(
        self,
        _name: str,
        status: str,
        steps: list[dict[str, Any]],
        expected: list[str],
        next_step: str | None,
        staged: list[dict[str, Any]] | None = None,
    ) -> None:
        flow = HogFlow.objects.create(
            team=self.team,
            name="Flow",
            status=status,
            actions=[_trigger(), *steps],
            draft={"actions": [_trigger(), *staged]} if staged else None,
        )

        detail = self.client.get(self._url(str(flow.id))).json()
        listed = self.client.get(self._url()).json()["results"][0]
        listed_for_mcp = self.client.get(self._url(), HTTP_X_POSTHOG_CLIENT="mcp").json()["results"][0]

        assert [warning["code"] for warning in detail["warnings"]] == expected
        assert listed["warnings"] == detail["warnings"]
        assert listed_for_mcp["warnings"] == detail["warnings"]
        setup_url = absolute_uri(f"/project/{self.team.id}/workflows/channels/email/new")
        for warning in detail["warnings"]:
            assert warning["message"] == (
                "This live workflow has email steps on the PostHog test sender. They reach only verified members "
                f"of your organization, and everyone else is skipped. To reach your users, {next_step}. "
                f"If you don't have a verified sender yet, set up your sending domain: {setup_url}"
            )

    @parameterized.expand([("live", False), ("staged_draft", True)])
    def test_a_stored_sandbox_step_stays_editable_without_the_flag(self, _name: str, in_draft: bool) -> None:
        flow = HogFlow.objects.create(
            team=self.team,
            name="Sandbox flow",
            status="active" if in_draft else "draft",
            actions=[_trigger()] if in_draft else [_trigger(), _sandbox_step()],
            draft={"actions": [_trigger(), _sandbox_step()]} if in_draft else None,
        )

        with _flag(False):
            response = self.client.patch(
                self._url(str(flow.id)),
                {"status": "draft", "actions": [_trigger(), _sandbox_step(subject="Edited")]},
                format="json",
            )

        assert response.status_code == 200, response.json()
        assert HogFlow.objects.get(id=flow.id).actions[1]["config"]["inputs"]["email"]["value"]["subject"] == "Edited"

    @parameterized.expand(
        [
            ("create", None),
            ("test_run_override", {}),
            ("test_run_override_claiming_no_owner", {"origin_product": None}),
        ]
    )
    def test_a_workflow_owned_by_another_product_cannot_hold_a_sandbox_step(
        self, _name: str, override_extra: dict[str, Any] | None
    ) -> None:
        with _flag(True):
            if override_extra is None:
                response = self.client.post(self._url(), _flow(_sandbox_step(), origin_product="loops"), format="json")
            else:
                owned = HogFlow.objects.create(
                    team=self.team, name="Loop", status="draft", origin_product="loops", actions=[_trigger()]
                )
                response = self.client.post(
                    f"{self._url(str(owned.id))}/invocations",
                    {
                        "configuration": _flow(_sandbox_step(), **override_extra),
                        "globals": {"event": {"event": "$pageview", "properties": {}}},
                    },
                    format="json",
                )

        assert response.status_code == 400, response.json()
        assert "Only workflows can use the PostHog test sender" in response.json()["detail"]
        assert not HogFlow.objects.filter(actions__contains=[{"type": "email_sandbox"}]).exists()

    @parameterized.expand(
        [
            ("new_value_on_publish", None, "active", "This sender can't send email from a workflow"),
            ("stored_value_on_publish", "live", "active", "email sender can't be found"),
            ("value_only_in_the_staged_draft", "draft", "active", "This sender can't send email from a workflow"),
            ("new_value_in_a_web_draft_save", None, "draft", "This sender can't send email from a workflow"),
        ]
    )
    def test_an_email_step_cannot_newly_send_from_the_sandbox_row(
        self, _name: str, stored_in: str | None, saved_status: str, error: str
    ) -> None:
        sync_template_to_db(_email_function_template())
        sandbox_row = Integration.objects.create(
            team=self.team, kind="email_sandbox", integration_id="posthog-managed-sandbox", config={}
        )
        flow = HogFlow.objects.create(
            team=self.team,
            name="Own email flow",
            status="draft",
            actions=[_trigger(), _own_email_step(sandbox_row.id)] if stored_in == "live" else [_trigger()],
            draft={"actions": [_trigger(), _own_email_step(sandbox_row.id)]} if stored_in == "draft" else None,
        )

        response = self.client.patch(
            self._url(str(flow.id)),
            {
                "status": saved_status,
                "actions": [_trigger(), _own_email_step(sandbox_row.id)],
                "edges": [{"from": "trigger_node", "to": OWN_EMAIL_STEP_ID, "type": "continue"}],
            },
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert error in response.json()["detail"]


class TestSandboxEmailStepsOverTheApi(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_template_to_db(_email_function_template())

    def _verified_sender(self) -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="email",
            integration_id="mail.example.com",
            config={"domain": "mail.example.com", "provider": "ses", "verified": True},
        )

    def _patch_email(self, flow: HogFlow, step_id: str, body: dict[str, Any]) -> Any:
        return self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow.id}/actions/{step_id}/email", body, format="json"
        )

    def _stored_step(self, flow: HogFlow) -> dict[str, Any]:
        return HogFlow.objects.get(id=flow.id).actions[1]

    def _sandbox_sender_is_set_up(self) -> bool:
        return Integration.objects.filter(
            team=self.team, kind="email_sandbox", integration_id="posthog-managed-sandbox"
        ).exists()

    def test_the_email_patch_edits_a_sandbox_step(self) -> None:
        flow = HogFlow.objects.create(
            team=self.team, name="Flow", status="draft", actions=[_trigger(), _sandbox_step()]
        )

        with _flag(False):
            response = self._patch_email(
                flow, SANDBOX_STEP_ID, {"email_patch": {"subject": "Edited", "to": {"email": "ana@example.com"}}}
            )

        assert response.status_code == 200, response.json()
        value = self._stored_step(flow)["config"]["inputs"]["email"]["value"]
        assert (value["subject"], value["to"]["email"]) == ("Edited", "ana@example.com")

    @parameterized.expand([("reply_to", {"replyTo": "a@example.com"}), ("sender", {"from": {"integrationId": 1}})])
    def test_the_email_patch_refuses_own_sender_fields_on_a_sandbox_step(self, _name: str, patch: dict) -> None:
        flow = HogFlow.objects.create(
            team=self.team, name="Flow", status="draft", actions=[_trigger(), _sandbox_step()]
        )

        response = self._patch_email(flow, SANDBOX_STEP_ID, {"email_patch": patch})

        assert response.status_code == 400, response.json()
        assert "set sender: 'own'" in response.json()["detail"]
        assert self._stored_step(flow) == _sandbox_step()

    @parameterized.expand(
        [
            ("plain", {}, {}, {}, None),
            ("reply_to_kept", {"replyTo": "a@example.com"}, {}, {}, "can't keep these settings: replyTo"),
            (
                "reply_to_cleared_in_the_patch",
                {"replyTo": "a@example.com"},
                {},
                {"email_patch": {"replyTo": None}},
                None,
            ),
            ("reply_to_dropped", {"replyTo": "a@example.com"}, {}, {"drop_own_sender_settings": True}, None),
            (
                "sender_rotation_that_is_not_a_list",
                {},
                {},
                {"email_patch": {"from": {"integrationIds": 42}}},
                "can't keep these settings: from.integrationIds",
            ),
            ("cc_kept", {"cc": "c@example.com"}, {}, {}, "can't keep these settings: cc and bcc"),
            ("bcc_kept", {"bcc": "b@example.com"}, {}, {}, "can't keep these settings: cc and bcc"),
            ("tracking_off_kept", {}, {"tracking_enabled": False}, {}, "can't keep these settings: tracking_enabled"),
            (
                "click_tracking_off_kept",
                {},
                {"click_tracking_enabled": False},
                {},
                "can't keep these settings: click_tracking_enabled",
            ),
            ("utm_tags_kept", {}, {"utm_tags_enabled": True}, {}, "can't keep these settings: utm_tags_enabled"),
            (
                "run_link_tag_off_kept",
                {},
                {"run_link_tag_enabled": False},
                {},
                "can't keep these settings: run_link_tag_enabled: false",
            ),
        ]
    )
    def test_the_email_patch_switches_a_step_to_the_sandbox_sender(
        self, _name: str, own_value: dict, own_config: dict, extra: dict, refusal: str | None
    ) -> None:
        own_step = _own_email_step(self._verified_sender().id, **own_value)
        own_step["config"].update(own_config)
        flow = HogFlow.objects.create(team=self.team, name="Flow", status="draft", actions=[_trigger(), own_step])

        with _flag(True):
            response = self._patch_email(flow, OWN_EMAIL_STEP_ID, {"sender": "sandbox", **extra})

        if refusal:
            assert response.status_code == 400, response.json()
            assert refusal in response.json()["detail"]
            assert self._stored_step(flow) == own_step
            assert not self._sandbox_sender_is_set_up()
            return
        assert response.status_code == 200, response.json()
        stored = self._stored_step(flow)
        assert stored["type"] == "email_sandbox"
        assert stored["config"]["inputs"]["email"]["value"] == {
            "to": {"email": "{{ person.properties.email }}"},
            "subject": "Hello",
            "text": "Hello",
            "html": "",
        }
        assert self._sandbox_sender_is_set_up()

    @parameterized.expand(
        [
            ("flag_off", False, False, OWN_EMAIL_STEP_ID, "PostHog test sender isn't available"),
            ("organization_blocked", True, True, OWN_EMAIL_STEP_ID, "can't use the PostHog test sender"),
            ("step_id_the_provider_cannot_tag", True, False, "welcome:email", "Add a new email step"),
            ("sensitive_step", True, False, OWN_EMAIL_STEP_ID, "This step is sensitive", True),
        ]
    )
    def test_the_email_patch_refuses_a_switch_the_sandbox_sender_cannot_take(
        self, _name: str, enabled: bool, blocked: bool, step_id: str, refusal: str, sensitive: bool = False
    ) -> None:
        if blocked:
            SandboxSenderOrganizationBlock.objects.create(organization=self.organization, reason="test")
        own_step = _own_email_step(self._verified_sender().id, step_id=step_id)
        if sensitive:
            own_step["config"]["sensitive"] = True
        flow = HogFlow.objects.create(team=self.team, name="Flow", status="draft", actions=[_trigger(), own_step])

        with _flag(enabled):
            response = self._patch_email(flow, step_id, {"sender": "sandbox"})

        assert response.status_code == 400, response.json()
        assert refusal in response.json()["detail"]
        assert self._stored_step(flow) == own_step

    @parameterized.expand(
        [
            ("with_a_verified_sender", "verified", "liquid", 200, None),
            ("without_a_sender", None, "liquid", 400, "email_patch.from.integrationId"),
            ("with_a_sender_whose_domain_is_unverified", "unverified", "liquid", 400, "isn't verified"),
            ("with_an_unverified_sender_in_its_rotation", "unverified_in_rotation", "liquid", 400, "isn't verified"),
            ("from_a_step_written_in_hog", "verified", "hog", 400, "Liquid"),
        ]
    )
    def test_the_email_patch_switches_a_sandbox_step_back_to_an_own_sender(
        self, _name: str, sender: str | None, templating: str, expected: int, refusal: str | None
    ) -> None:
        verified_id = self._verified_sender().id
        unverified_id = Integration.objects.create(
            team=self.team,
            kind="email",
            integration_id="pending.example.com",
            config={"domain": "pending.example.com", "provider": "ses", "verified": False},
        ).id
        sender_id = unverified_id if sender == "unverified" else verified_id
        sandbox_step = _sandbox_step(templating=templating)
        flow = HogFlow.objects.create(team=self.team, name="Flow", status="draft", actions=[_trigger(), sandbox_step])
        email_patch: dict[str, Any] = {"from": {"integrationId": sender_id}} if sender else {"subject": "Edited"}
        if sender == "unverified_in_rotation":
            email_patch["from"]["integrationIds"] = [verified_id, unverified_id]

        response = self._patch_email(flow, SANDBOX_STEP_ID, {"sender": "own", "email_patch": email_patch})

        assert response.status_code == expected, response.json()
        stored = self._stored_step(flow)
        if refusal is None:
            assert stored["type"] == "function_email"
            assert stored["config"]["inputs"]["email"]["value"]["from"] == {"integrationId": sender_id}
            assert stored["config"]["inputs"]["email"]["value"]["subject"] == "Hello"
        else:
            assert refusal in response.json()["detail"]
            assert stored == sandbox_step

    def test_an_api_test_run_neither_moves_new_steps_nor_sets_up_the_sandbox_sender(self) -> None:
        flow = HogFlow.objects.create(team=self.team, name="Flow", status="draft", actions=[_trigger()])

        with _flag(True), responses.RequestsMock() as executor:
            executor.post(
                f"{settings.CDP_API_URL}/api/projects/{self.team.id}/hog_flows/{flow.id}/invocations",
                json={"status": "success"},
            )
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}/invocations",
                {
                    "configuration": _flow(_own_email_step(None)),
                    "globals": {"event": {"event": "$pageview", "properties": {}}},
                },
                format="json",
                HTTP_USER_AGENT="posthog-cli",
            )
            sent = [json.loads(call.request.body) for call in executor.calls]

        assert response.status_code == 200, response.json()
        sent_steps = sent[0]["configuration"]["actions"]
        assert [step["type"] for step in sent_steps] == ["trigger", "function_email"]
        assert not self._sandbox_sender_is_set_up()

    @parameterized.expand(
        [
            ("mcp_without_a_verified_sender", {"HTTP_X_POSTHOG_CLIENT": "mcp"}, True, False, "email_sandbox"),
            ("mcp_with_a_verified_sender", {"HTTP_X_POSTHOG_CLIENT": "mcp"}, True, True, "function_email"),
            ("mcp_without_the_adoption_flag", {"HTTP_X_POSTHOG_CLIENT": "mcp"}, False, False, "function_email"),
            ("web_editor", {}, True, False, "function_email"),
            ("mcp_with_an_empty_sender", {"HTTP_X_POSTHOG_CLIENT": "mcp"}, True, False, "email_sandbox", ""),
            (
                "mcp_with_a_list_for_the_address",
                {"HTTP_X_POSTHOG_CLIENT": "mcp"},
                True,
                False,
                "email_sandbox",
                {"integrationId": None, "email": []},
            ),
            ("mcp_sensitive_step", {"HTTP_X_POSTHOG_CLIENT": "mcp"}, True, False, "function_email", None, True),
            (
                "mcp_with_the_run_link_tag_off",
                {"HTTP_X_POSTHOG_CLIENT": "mcp"},
                True,
                False,
                "function_email",
                None,
                False,
                {"run_link_tag_enabled": False},
            ),
        ]
    )
    def test_a_new_email_step_from_the_api_starts_on_the_sandbox_sender_without_a_verified_sender(
        self,
        _name: str,
        headers: dict,
        enabled: bool,
        verified: bool,
        expected_type: str,
        sender: Any = None,
        sensitive: bool = False,
        config: dict | None = None,
    ) -> None:
        if verified:
            self._verified_sender()
        step = _own_email_step(None)
        if sensitive:
            step["config"]["sensitive"] = True
        if sender is not None:
            step["config"]["inputs"]["email"]["value"]["from"] = sender
        step["config"].update(config or {})

        with _flag(enabled):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows", _flow(step), format="json", **headers
            )

        assert response.status_code == 201, response.json()
        stored = HogFlow.objects.get(id=response.json()["id"]).actions[1]
        assert stored["type"] == expected_type
        assert stored["config"].items() >= (config or {}).items()
        assert self._sandbox_sender_is_set_up() == (expected_type == "email_sandbox")

    @parameterized.expand([("a_string", "false"), ("a_number", 0), ("null", None)])
    def test_a_senderless_api_email_refuses_a_run_link_tag_switch_that_is_not_a_boolean(
        self, _name: str, sent: Any
    ) -> None:
        step = _own_email_step(None)
        step["config"]["run_link_tag_enabled"] = sent

        with _flag(True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows", _flow(step), format="json", HTTP_X_POSTHOG_CLIENT="mcp"
            )

        assert response.status_code == 400, response.json()
        assert "run_link_tag_enabled" in str(response.json())
        assert not HogFlow.objects.filter(team=self.team).exists()
        assert not self._sandbox_sender_is_set_up()

    @parameterized.expand([("no_sender", {}), ("a_sender_that_is_not_an_object", {"from": True})])
    def test_enabling_refuses_a_senderless_email_that_keeps_the_run_link_tag_off(self, _: str, value: dict) -> None:
        step = _own_email_step(None, **value)
        step["config"]["run_link_tag_enabled"] = False
        with _flag(True):
            created = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows", _flow(step), format="json", HTTP_X_POSTHOG_CLIENT="mcp"
            )
        assert created.status_code == 201, created.json()

        with _flag(True), _runtime(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{created.json()['id']}",
                {"status": "active"},
                format="json",
                HTTP_X_POSTHOG_CLIENT="mcp",
            )

        assert response.status_code == 400, response.json()
        assert "no sender" in str(response.json())
        assert HogFlow.objects.get(id=created.json()["id"]).status == "draft"

    @parameterized.expand(
        [
            ("a_stale_edit", "patch", {}, {"base_updated_at": "stale"}, 409, ["trigger"]),
            (
                "an_active_create_over_mcp",
                "post",
                {"HTTP_X_POSTHOG_CLIENT": "mcp"},
                {"status": "active"},
                400,
                ["trigger"],
            ),
            ("duplicate_step_ids", "post", {"HTTP_X_POSTHOG_CLIENT": "mcp"}, {"duplicate": True}, 400, ["trigger"]),
            ("a_graph_replacement_over_mcp", "patch", {"HTTP_X_POSTHOG_CLIENT": "mcp"}, {}, 400, ["trigger"]),
            (
                "an_enable_without_the_test_sender_warning",
                "patch",
                {},
                {"status": "active", "sandbox_sender_warned": False},
                409,
                ["trigger"],
            ),
            ("a_stale_edit_of_a_newer_staged_draft", "patch", {}, {"stage_draft": True}, 409, ["trigger"]),
            (
                "a_staged_save_with_a_stale_live_stamp",
                "patch",
                {},
                {"stage_draft": True, "stale_live": True},
                409,
                ["trigger"],
            ),
            ("a_live_edit_without_the_runtime", "patch", {}, {"runtime_off": True}, 400, ["trigger"]),
        ]
    )
    def test_a_save_the_api_refuses_on_the_test_sender_sets_up_no_test_sender(
        self, _name: str, method: str, headers: dict, extra: dict, expected_status: int, stored_types: list[str]
    ) -> None:
        stored = HogFlow.objects.create(team=self.team, name="Flow", status="draft", actions=[_trigger()])
        step = _own_email_step(None)
        body = _flow(
            step,
            **{key: value for key, value in extra.items() if key not in ("duplicate", "stale_live", "runtime_off")},
        )
        if extra.get("duplicate"):
            body["actions"].append(deepcopy(step))
        if extra.get("base_updated_at"):
            body["base_updated_at"] = (stored.updated_at - timedelta(minutes=1)).isoformat()
        if extra.get("stage_draft"):
            HogFlow.objects.filter(id=stored.id).update(
                status="active",
                draft={"actions": [_trigger()], "edges": []},
                draft_updated_at=stored.updated_at + timedelta(minutes=1),
            )
            del body["status"]
            body["base_updated_at"] = stored.updated_at.isoformat()
            if extra.get("stale_live"):
                body["base_updated_at"] = (stored.updated_at + timedelta(minutes=1)).isoformat()
                body["base_live_updated_at"] = (stored.updated_at - timedelta(minutes=1)).isoformat()
        if extra.get("runtime_off"):
            HogFlow.objects.filter(id=stored.id).update(status="active")
            del body["status"]
        headers = headers or {"HTTP_USER_AGENT": "posthog-cli"}

        with _flag(True), _runtime(not extra.get("runtime_off")):
            if method == "post":
                response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", body, format="json", **headers)
            else:
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/hog_flows/{stored.id}", body, format="json", **headers
                )

        assert response.status_code == expected_status, response.json()
        assert not self._sandbox_sender_is_set_up()
        assert [
            (flow_id, [action["type"] for action in actions])
            for flow_id, actions in HogFlow.objects.filter(team=self.team).values_list("id", "actions")
        ] == [(stored.id, stored_types)]

    def _sender(self, domain: str, stopped: bool) -> Integration:
        config: dict[str, Any] = {"domain": domain, "provider": "ses", "verified": True}
        if stopped:
            config["ses_sending_status"] = "failed"
        return Integration.objects.create(team=self.team, kind="email", integration_id=domain, config=config)

    @parameterized.expand(
        [
            ("only_one_verified_sender", [False], None, "function_email", 0),
            ("the_project_default_of_several", [False, False], 1, "function_email", 1),
            ("several_senders_and_no_default", [False, False], None, "function_email", None),
            ("a_stopped_default_and_one_that_delivers", [True, False], 0, "function_email", 1),
            ("only_stopped_senders", [True], None, "function_email", None),
            ("null_sender_fields", [False], None, "function_email", 0, True, None, True),
            ("without_the_adoption_flag", [False], None, "function_email", None, False),
            (
                "a_custom_address_on_the_sender_domain",
                [False],
                None,
                "function_email",
                None,
                True,
                "hi@mail0.example.com",
            ),
        ]
    )
    def test_a_new_api_email_step_without_a_sender_gets_the_sender_the_editor_would_pick(
        self,
        _name: str,
        stopped: list[bool],
        default_index: int | None,
        expected_type: str,
        expected_index: int | None,
        enabled: bool = True,
        custom_address: str | None = None,
        null_fields: bool = False,
    ) -> None:
        senders = [self._sender(f"mail{index}.example.com", is_stopped) for index, is_stopped in enumerate(stopped)]
        if default_index is not None:
            set_default_email_sender_if_unset(self.team.id, senders[default_index].id)
        sender = {"integrationId": None, "email": custom_address} if custom_address else {"integrationId": None}
        if null_fields:
            sender = {"integrationId": None, "email": None, "name": None, "integrationIds": None}
        step = _own_email_step(None)
        step["config"]["inputs"]["email"]["value"]["from"] = sender

        with _flag(enabled):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows",
                _flow(step),
                format="json",
                HTTP_X_POSTHOG_CLIENT="mcp",
            )

        assert response.status_code == 201, response.json()
        stored = HogFlow.objects.get(id=response.json()["id"]).actions[1]
        assert stored["type"] == expected_type
        if expected_type == "function_email":
            expected_id = senders[expected_index].id if expected_index is not None else None
            expected_from = {"integrationId": expected_id} if null_fields else {**sender, "integrationId": expected_id}
            assert stored["config"]["inputs"]["email"]["value"]["from"] == expected_from
        assert self._sandbox_sender_is_set_up() == (expected_type == "email_sandbox")

    @parameterized.expand(
        [
            ("an_address_list", {"integrationId": None, "email": ["hi@mail0.example.com"]}),
            ("false", False),
            ("an_empty_list", []),
            ("a_list_for_the_sender_name", {"integrationId": None, "name": []}),
            ("text_for_the_sender_list", {"integrationId": None, "integrationIds": ""}),
            ("an_empty_address_list_with_only_stopped_senders", {"integrationId": None, "email": []}, True),
            (
                "an_address_list_with_only_stopped_senders",
                {"integrationId": None, "email": ["hi@mail0.example.com"]},
                True,
            ),
        ]
    )
    def test_a_new_api_email_step_with_a_malformed_sender_is_refused(
        self, _name: str, sender: Any, only_stopped: bool = False
    ) -> None:
        self._sender("mail0.example.com", stopped=only_stopped)
        step = _own_email_step(None)
        step["config"]["inputs"]["email"]["value"]["from"] = sender

        with _flag(True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows",
                _flow(step),
                format="json",
                HTTP_X_POSTHOG_CLIENT="mcp",
            )

        assert response.status_code == 400, response.json()

    def test_an_api_save_that_pads_a_stored_step_id_leaves_that_step_without_a_sender(self) -> None:
        self._sender("mail0.example.com", stopped=False)
        flow = _flow(_own_email_step(None))
        with _flag(False):
            created = self.client.post(f"/api/projects/{self.team.id}/hog_flows", flow, format="json")
        padded = deepcopy(flow["actions"])
        padded[1]["id"] = f" {OWN_EMAIL_STEP_ID} "

        with _flag(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{created.json()['id']}",
                {"actions": padded, "edges": flow["edges"]},
                format="json",
                HTTP_USER_AGENT="posthog-cli",
            )

        assert response.status_code == 200, response.json()
        stored = HogFlow.objects.get(id=created.json()["id"]).actions[1]
        assert (stored["id"], stored["config"]["inputs"]["email"]["value"]["from"]) == (
            OWN_EMAIL_STEP_ID,
            {"integrationId": None},
        )

    @parameterized.expand(
        [
            ("web_save", True, SANDBOX_STEP_ID),
            ("real_test", True, SANDBOX_STEP_ID),
            ("real_test", False, "trigger_node"),
            ("real_test", False, None),
            ("mocked_test", False, SANDBOX_STEP_ID),
            ("real_test", False, SANDBOX_STEP_ID, True),
        ]
    )
    def test_a_test_sender_step_sets_up_the_test_sender_before_it_sends(
        self, path: str, expected: bool, tested_step: str | None, setup_fails: bool = False
    ) -> None:
        fault = (
            patch.object(IntegrationManager.email_sandbox.credentials, "create", side_effect=self._failing_sql)
            if setup_fails
            else nullcontext()
        )
        set_up_at_forward: list[bool] = []
        forwarded: list[dict] = []

        def forward(request: Any) -> tuple[int, dict, str]:
            set_up_at_forward.append(self._sandbox_sender_is_set_up())
            forwarded.append(json.loads(request.body))
            return 200, {}, json.dumps({"status": "success"})

        with (
            _flag(True),
            _runtime(True),
            fault,
            responses.RequestsMock(assert_all_requests_are_fired=False) as executor,
        ):
            executor.add_callback(
                responses.POST,
                f"{settings.CDP_API_URL}/api/projects/{self.team.id}/hog_flows/new/invocations",
                callback=forward,
                content_type="application/json",
            )
            if path == "web_save":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/hog_flows", _flow(_sandbox_step()), format="json"
                )
            else:
                response = self.client.post(
                    f"/api/projects/{self.team.id}/hog_flows/new/invocations",
                    {
                        "configuration": _flow(_sandbox_step()),
                        "globals": {"event": {"event": "$pageview", "distinct_id": "person-1", "properties": {}}},
                        **({"current_action_id": tested_step} if tested_step else {}),
                        "mock_async_functions": path == "mocked_test",
                    },
                    format="json",
                )

        assert response.status_code in (200, 201), response.json()
        assert self._sandbox_sender_is_set_up() == expected
        assert set_up_at_forward == ([] if path == "web_save" else [expected])
        assert [(body.get("current_action_id"), body["mock_async_functions"]) for body in forwarded] == (
            [] if path == "web_save" else [(tested_step, path == "mocked_test")]
        )

    def _failing_sql(self, *args: Any, **kwargs: Any) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 / 0")

    def test_a_new_api_step_stays_on_the_test_sender_when_its_setup_fails(self) -> None:
        fault = patch.object(IntegrationManager.email_sandbox.credentials, "create", side_effect=self._failing_sql)

        with _flag(True), fault:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows",
                _flow(_own_email_step(None)),
                format="json",
                HTTP_X_POSTHOG_CLIENT="mcp",
            )

        assert response.status_code == 201, response.json()
        assert HogFlow.objects.get(id=response.json()["id"]).actions[1]["type"] == "email_sandbox"
        assert not self._sandbox_sender_is_set_up()

    @parameterized.expand(
        [
            ("setup_fails", False),
            ("already_set_up", True),
        ]
    )
    def test_a_save_never_waits_on_test_sender_setup(self, _name: str, already_set_up: bool) -> None:
        if already_set_up:
            provision_sandbox_sender(self.team, self.user)
        rows_before = list(
            Integration.objects.filter(team=self.team, kind="email_sandbox").values_list("id", flat=True)
        )
        fault = patch.object(IntegrationManager.email_sandbox.credentials, "create", side_effect=self._failing_sql)

        with (
            _flag(True),
            _runtime(True),
            fault,
            capture_logs() as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows", _flow(_sandbox_step()), format="json"
            )

        assert response.status_code == 201, response.json()
        stored = HogFlow.objects.get(id=response.json()["id"]).actions[1]
        assert stored["type"] == "email_sandbox"
        assert [
            (log["workflow_id"], log["action_ids"]) for log in logs if log["event"] == "sandbox_sender_setup_failed"
        ] == ([] if already_set_up else [(response.json()["id"], [stored["id"]])])
        assert (
            list(Integration.objects.filter(team=self.team, kind="email_sandbox").values_list("id", flat=True))
            == rows_before
        )

    @parameterized.expand(
        [
            ("from_a_saved_template", "template_uuid", "Library subject"),
            ("from_a_saved_template_named_in_template_id", "template_id", "Library subject"),
            ("without_a_templating_language", "inline", "Hello"),
            ("with_inline_html_and_no_design", "inline_html", "Hello"),
        ]
    )
    def test_a_new_email_step_from_the_api_keeps_its_content_on_the_sandbox_sender(
        self, _name: str, content: str, subject: str
    ) -> None:
        step = _own_email_step(None)
        if content == "inline_html":
            step["config"]["inputs"]["email"]["value"]["html"] = "<p>Hello</p>"
        elif content != "inline":
            template_id = create_message_template_for_test(
                team_id=self.team.id,
                name="Welcome",
                content={
                    "templating": "liquid",
                    "email": {"subject": "Library subject", "text": "Hi {{ person.properties.name }}", "html": ""},
                },
            )
            step["config"][content] = str(template_id)
            step["config"]["inputs"]["email"]["value"] = {"to": {"email": "{{ person.properties.email }}"}}
        else:
            step["config"]["inputs"]["email"].pop("templating")

        with _flag(True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows", _flow(step), format="json", HTTP_X_POSTHOG_CLIENT="mcp"
            )

        assert response.status_code == 201, response.json()
        stored = HogFlow.objects.get(id=response.json()["id"]).actions[1]
        assert stored["type"] == "email_sandbox"
        assert stored["config"]["inputs"]["email"]["templating"] == "liquid"
        assert stored["config"]["inputs"]["email"]["value"]["subject"] == subject
        if content == "inline_html":
            assert isinstance(stored["config"]["inputs"]["email"]["value"]["design"], dict)

    @parameterized.expand(
        [
            ("a_step_id_that_is_not_text", "id", ["not", "an", "id"]),
            ("no_config", "config", None),
            ("a_saved_template_that_does_not_exist", "template_uuid", "00000000-0000-4000-8000-000000000002"),
            ("no_subject", "subject", None),
        ]
    )
    def test_a_new_api_email_step_that_is_refused_sets_up_nothing(self, _name: str, key: str, value: Any) -> None:
        step = _own_email_step(None)
        if key == "template_uuid":
            step["config"]["template_uuid"] = value
            step["config"]["inputs"]["email"]["value"] = {"to": {"email": "{{ person.properties.email }}"}}
        elif key == "subject":
            del step["config"]["inputs"]["email"]["value"]["subject"]
        else:
            step[key] = value

        with _flag(True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows", _flow(step), format="json", HTTP_X_POSTHOG_CLIENT="mcp"
            )

        assert response.status_code == 400, response.json()
        assert not self._sandbox_sender_is_set_up()

    def test_a_stale_api_save_that_adds_an_email_step_changes_no_workflow(self) -> None:
        flow = HogFlow.objects.create(team=self.team, name="Flow", status="draft", actions=[_trigger()])
        loaded_before_another_save = (flow.updated_at - timedelta(minutes=1)).isoformat()

        with _flag(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}",
                {**_flow(_own_email_step(None)), "base_updated_at": loaded_before_another_save},
                format="json",
                HTTP_USER_AGENT="posthog-cli",
            )

        assert response.status_code == 409, response.json()
        assert HogFlow.objects.get(id=flow.id).actions == [_trigger()]

    def test_switching_a_step_in_a_workflow_that_does_not_exist_sets_up_nothing(self) -> None:
        with _flag(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/00000000-0000-4000-8000-000000000001/actions/"
                f"{OWN_EMAIL_STEP_ID}/email",
                {"sender": "sandbox"},
                format="json",
            )

        assert response.status_code == 404, response.json()
        assert not self._sandbox_sender_is_set_up()

    def _active_flow_with_draft(
        self, live_step: dict[str, Any], draft_step: dict[str, Any], status: str, *more_draft_steps: dict[str, Any]
    ) -> HogFlow:
        def edges(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
            ids = ["trigger_node", *(step["id"] for step in steps)]
            return [{"from": source, "to": target, "type": "continue"} for source, target in zip(ids, ids[1:])]

        draft_steps = [draft_step, *more_draft_steps]
        return HogFlow.objects.create(
            team=self.team,
            name="Flow",
            status=status,
            actions=[_trigger(), live_step],
            edges=edges([live_step]),
            draft={"actions": [_trigger(), *draft_steps], "edges": edges(draft_steps)},
        )

    @parameterized.expand(
        [
            ("moves_a_step_onto_the_test_sender", "own", "active", False, True),
            ("keeps_the_same_test_sender_step", "sandbox", "active", False, False),
            ("adds_a_second_test_sender_step", "sandbox", "active", True, True),
            ("of_a_disabled_workflow", "own", "draft", False, False),
        ]
    )
    def test_the_publish_preview_says_whether_it_moves_steps_onto_the_test_sender(
        self, _name: str, live_sender: str, status: str, adds_a_step: bool, expected: bool
    ) -> None:
        live_step = (
            _own_email_step(self._verified_sender().id, step_id=SANDBOX_STEP_ID)
            if live_sender == "own"
            else _sandbox_step()
        )
        added = [{**_sandbox_step(), "id": "action_email_sandbox_2"}] if adds_a_step else []
        flow = self._active_flow_with_draft(live_step, _sandbox_step(), status, *added)

        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow.id}/publish", {}, format="json")

        assert response.status_code == 200, response.json()
        assert response.json()["moves_to_sandbox_sender"] is expected

    @parameterized.expand(
        [
            ("unwarned_after_a_live_move_off_the_test_sender", True, False, 409),
            ("warned_after_a_live_move_off_the_test_sender", True, True, 200),
            ("without_saying_after_a_live_move_off_the_test_sender", True, None, 200),
            ("unwarned_with_no_live_change", False, False, 200),
        ]
    )
    def test_publish_refuses_test_sender_steps_its_preview_did_not_warn_about(
        self, _name: str, live_moves_off: bool, warned: bool | None, expected: int
    ) -> None:
        verified_id = self._verified_sender().id
        flow = self._active_flow_with_draft(_sandbox_step(), _sandbox_step(), "active")
        with _flag(True), _runtime(True):
            preview = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}/publish", {}, format="json"
            ).json()
            assert preview["moves_to_sandbox_sender"] is False
            if live_moves_off:
                switched = self._patch_email(
                    flow, SANDBOX_STEP_ID, {"sender": "own", "email_patch": {"from": {"integrationId": verified_id}}}
                )
                assert switched.status_code == 200, switched.json()
                assert self._stored_step(flow)["type"] == "function_email"
            body: dict[str, Any] = {"confirm": True, "confirm_token": preview["confirm_token"]}
            if warned is not None:
                body["sandbox_sender_warned"] = warned
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}/publish", body, format="json"
            )

        assert response.status_code == expected, response.json()
        stored = HogFlow.objects.get(id=flow.id)
        assert (stored.draft is not None) == (expected == 409)

    @parameterized.expand(
        [
            ("unwarned_onto_the_test_sender", "sandbox", False, 409),
            ("warned_onto_the_test_sender", "sandbox", True, 200),
            ("without_saying_onto_the_test_sender", "sandbox", None, 200),
            ("unwarned_on_an_own_sender", "own", False, 200),
            ("unwarned_as_a_string", "sandbox", "false", 409),
            ("not_a_boolean", "sandbox", "maybe", 400),
            ("a_number", "sandbox", 1, 400),
            ("a_yes", "sandbox", "yes", 400),
        ]
    )
    def test_enabling_refuses_test_sender_steps_it_did_not_warn_about(
        self, _name: str, sender: str, warned: bool | int | str | None, expected: int
    ) -> None:
        step = _sandbox_step() if sender == "sandbox" else _own_email_step(self._verified_sender().id)
        definition = _flow(step)
        flow = HogFlow.objects.create(
            team=self.team, name="Flow", status="draft", actions=definition["actions"], edges=definition["edges"]
        )
        body: dict[str, Any] = {"status": "active"}
        if warned is not None:
            body["sandbox_sender_warned"] = warned
        with _flag(True), _runtime(True):
            response = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow.id}", body, format="json")

        assert response.status_code == expected, response.json()
        assert HogFlow.objects.get(id=flow.id).status == ("active" if expected == 200 else "draft")

    def test_enabling_a_staged_save_refuses_the_stored_test_sender_steps(self) -> None:
        own_step = _own_email_step(self._verified_sender().id)
        definition = _flow(_sandbox_step())
        flow = HogFlow.objects.create(
            team=self.team, name="Flow", status="active", actions=definition["actions"], edges=definition["edges"]
        )
        staged = _flow(own_step)

        def update_after_concurrent_disable(**kwargs: Any) -> Any:
            HogFlow.objects.filter(pk=flow.id).update(status="draft")
            return update_workflow(**kwargs)

        with (
            _flag(True),
            _runtime(True),
            patch(
                "products.workflows.backend.presentation.views.hog_flow.update_workflow",
                side_effect=update_after_concurrent_disable,
            ),
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}",
                {
                    "status": "active",
                    "stage_draft": True,
                    "actions": staged["actions"],
                    "edges": staged["edges"],
                    "sandbox_sender_warned": False,
                },
                format="json",
            )

        assert response.status_code == 409, response.json()
        assert HogFlow.objects.get(id=flow.id).status == "draft"


def _committed_workflow_names(team_id: int) -> list[str]:
    names: list[list[str]] = []

    def read() -> None:
        try:
            names.append(
                sorted(name or "" for name in HogFlow.objects.filter(team_id=team_id).values_list("name", flat=True))
            )
        finally:
            connection.close()

    reader = threading.Thread(target=read)
    reader.start()
    reader.join()
    return names[0]


class TestSandboxSenderSetupAfterCommit(NonAtomicAPIBaseTest):
    @classmethod
    def setUpClass(cls) -> None:
        pass

    def setUp(self) -> None:
        self.setUpTestData()
        super().setUp()
        sync_template_to_db(_email_function_template())

    @parameterized.expand([("create", False), ("update", True)])
    def test_a_failed_setup_inside_the_save_runs_again_after_the_save_commits(self, _name: str, stored: bool) -> None:
        flow = _flow(_sandbox_step(), name="Saved")
        if stored:
            stored_flow = HogFlow.objects.create(team=self.team, name="Stored", status="draft", actions=[_trigger()])
        create = IntegrationManager.email_sandbox.credentials.create
        committed_names_at_each_setup: list[list[str]] = []

        def fail_first_then_create(*args: Any, **kwargs: Any) -> Any:
            committed_names_at_each_setup.append(_committed_workflow_names(self.team.id))
            if len(committed_names_at_each_setup) == 1:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1 / 0")
            return create(*args, **kwargs)

        fault = patch.object(IntegrationManager.email_sandbox.credentials, "create", side_effect=fail_first_then_create)

        with _flag(True), _runtime(True), fault:
            if stored:
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/hog_flows/{stored_flow.id}", flow, format="json"
                )
            else:
                response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", flow, format="json")

        assert response.status_code == (200 if stored else 201), response.json()
        assert committed_names_at_each_setup == [["Stored"] if stored else [], ["Saved"]]
        assert Integration.objects.filter(
            team=self.team, kind="email_sandbox", integration_id="posthog-managed-sandbox"
        ).exists()


class TestSandboxTestOfASavedTemplate(APIBaseTest):
    def _sandbox_step_to_me(self) -> dict[str, Any]:
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        step = _sandbox_step()
        step["config"]["inputs"]["email"]["value"]["to"] = {"email": self.user.email, "name": ""}
        return step

    def _sandbox_step_to_a_teammate(self) -> dict[str, Any]:
        teammate = User.objects.create_and_join(self.organization, "teammate@example.com", None)
        teammate.is_email_verified = True
        teammate.save(update_fields=["is_email_verified"])
        step = _sandbox_step()
        step["config"]["inputs"]["email"]["value"]["to"] = {"email": teammate.email, "name": ""}
        return step

    def _category(self, category_type: str, deleted: bool = False, key: str | None = None) -> UUID:
        return create_message_category_for_test(
            team_id=self.team.id,
            key=key or category_type,
            name=category_type,
            category_type=category_type,
            deleted=deleted,
        )

    def _template(self, team_id: int | None = None, content: dict | None = None, **fields: Any) -> str:
        return str(
            create_message_template_for_test(
                team_id=team_id or self.team.id, name="Welcome", content=content or {}, **fields
            )
        )

    def _converted_template(self, category_id: UUID | None) -> tuple[str, str]:
        template_id = self._template(
            message_category_id=category_id, content={"email": {"subject": "Welcome", "html": "<p>Hi</p>"}}
        )
        sender = Integration.objects.create(
            team=self.team, kind="email", integration_id="hello@example.com", config={"verified": True}
        )
        converted = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/{template_id}/make_transactional/",
            {"from_integration_id": sender.id},
            format="json",
        )
        assert converted.status_code == 200, converted.json()
        return template_id, converted.json()["transactional_hog_flow_id"]

    def _turn_marketing(self, category_id: UUID | None) -> None:
        turned_marketing = self.client.patch(
            f"/api/environments/{self.team.id}/messaging_categories/{category_id}/",
            {"category_type": "marketing"},
            format="json",
        )
        assert turned_marketing.status_code == 200, turned_marketing.json()

    def _test(
        self,
        template_id: str | None,
        step: dict[str, Any] | None = None,
        staged_in: HogFlow | None = None,
        extra: dict[str, Any] | None = None,
    ) -> tuple[Any, list[dict]]:
        step = step or self._sandbox_step_to_me()
        flow_id = str(staged_in.id) if staged_in else "new"
        flow = _flow(step)
        flow["actions"].append({"id": "exit_node", "name": "Exit", "type": "exit", "config": {}})
        flow["edges"].append({"from": step["id"], "to": "exit_node", "type": "continue"})
        source = {"use_draft": True} if staged_in else {"configuration": flow}
        cdp_url = f"{settings.CDP_API_URL}/api/projects/{self.team.id}/hog_flows/{flow_id}/invocations"
        with _flag(True), _runtime(True), responses.RequestsMock(assert_all_requests_are_fired=False) as executor:
            executor.post(cdp_url, json={"status": "success"})
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}/invocations",
                {
                    **source,
                    "globals": {"event": {"event": "$pageview", "distinct_id": "person-1", "properties": {}}},
                    "current_action_id": step["id"],
                    "mock_async_functions": False,
                    **({"message_template_id": template_id} if template_id else {}),
                    **(extra or {}),
                },
                format="json",
            )
            forwarded = [json.loads(call.request.body) for call in executor.calls if call.request.url == cdp_url]
        return response, forwarded

    def _sent_category(self, forwarded: list[dict]) -> tuple[str | None, str | None, str | None]:
        [body] = forwarded
        [config] = [action["config"] for action in body["configuration"]["actions"] if action["id"] == SANDBOX_STEP_ID]
        return (
            config.get("message_category_id"),
            config.get("message_category_type"),
            body.get("verified_transactional_step_id"),
        )

    @parameterized.expand(
        [
            ("marketing_category", "marketing", False, False, "marketing"),
            ("transactional_category", "transactional", False, False, "transactional"),
            ("deleted_category", "marketing", True, False, "marketing"),
            ("transactional_template", "transactional", False, True, "transactional"),
            ("transactional_template_without_category", None, False, True, "transactional"),
            ("no_category", None, False, False, None),
            ("template_with_a_blank_type", "marketing", False, False, "marketing", ""),
            (
                "transactional_template_whose_workflow_was_deleted",
                "transactional",
                False,
                True,
                "marketing",
                "email",
                True,
            ),
            (
                "transactional_template_to_another_recipient",
                "transactional",
                False,
                True,
                "transactional",
                "email",
                False,
                False,
            ),
        ]
    )
    def test_a_saved_template_test_sends_as_the_saved_template(
        self,
        _name: str,
        category_type: str | None,
        category_deleted: bool,
        transactional: bool,
        expected_type: str | None,
        template_type: str = "email",
        workflow_deleted: bool = False,
        to_me: bool = True,
    ) -> None:
        category_id = self._category(category_type, deleted=category_deleted) if category_type else None
        if transactional:
            template_id, workflow_id = self._converted_template(category_id)
        else:
            template_id = self._template(message_category_id=category_id, type=template_type)
        if workflow_deleted:
            deleted = self.client.delete(f"/api/projects/{self.team.id}/hog_flows/{workflow_id}")
            assert deleted.status_code == 204
            self._turn_marketing(category_id)
        step = self._sandbox_step_to_me() if to_me else self._sandbox_step_to_a_teammate()
        step["config"].update(
            message_category_id=str(self._category("transactional", key="claimed")),
            message_category_type="transactional",
        )

        response, forwarded = self._test(template_id, step)

        assert response.status_code == 200, response.json()
        assert self._sent_category(forwarded) == (
            str(category_id) if category_id else None,
            expected_type,
            SANDBOX_STEP_ID if expected_type == "transactional" and to_me else None,
        )

    @parameterized.expand([("to_me", True), ("to_a_teammate", False)])
    def test_a_test_without_a_saved_template_keeps_its_category_and_verifies_only_a_test_to_me(
        self, _name: str, to_me: bool
    ) -> None:
        claimed_category = str(self._category("transactional", key="claimed"))
        step = self._sandbox_step_to_me() if to_me else self._sandbox_step_to_a_teammate()
        step["config"].update(message_category_id=claimed_category, message_category_type="transactional")

        response, forwarded = self._test(None, step, extra={"verified_transactional_step_id": SANDBOX_STEP_ID})

        assert response.status_code == 200, response.json()
        assert self._sent_category(forwarded) == (
            claimed_category,
            "transactional",
            SANDBOX_STEP_ID if to_me else None,
        )

    def test_a_category_of_another_team_does_not_classify_the_test(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        category_id = create_message_category_for_test(
            team_id=other_team.id, key="account", name="Account", category_type="transactional"
        )

        response, forwarded = self._test(self._template(message_category_id=category_id))

        assert response.status_code == 200, response.json()
        assert self._sent_category(forwarded) == (None, None, None)

    def _other_team_template(self) -> str:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        return self._template(team_id=other_team.id)

    @parameterized.expand(
        [
            ("protected", 400, "can't send sensitive emails"),
            ("other_team", 404, "This template doesn't exist"),
            ("deleted", 404, "This template doesn't exist"),
            ("push_template", 400, "isn't an email template"),
            ("transactional_in_marketing_category", 400, "in a marketing category"),
            ("not_a_test_sender_step", 400, "PostHog test sender step"),
            ("staged_draft", 400, "configuration of the request"),
        ]
    )
    def test_a_saved_template_test_is_refused_before_it_sends(self, case: str, status: int, message: str) -> None:
        step = None
        staged_in = None
        if case == "protected":
            template_id = self._template(sensitive=True)
        elif case == "other_team":
            template_id = self._other_team_template()
        elif case == "deleted":
            template_id = self._template(deleted=True)
        elif case == "push_template":
            template_id = self._template(type="push")
        elif case == "transactional_in_marketing_category":
            category_id = self._category("transactional")
            template_id, _ = self._converted_template(category_id)
            self._turn_marketing(category_id)
        elif case == "not_a_test_sender_step":
            template_id = self._template()
            step = {"id": "delay_node", "name": "Delay", "type": "delay", "config": {"delay_duration": "1h"}}
        else:
            template_id = self._template()
            staged = _flow(self._sandbox_step_to_me())
            staged_in = HogFlow.objects.create(
                team=self.team,
                name="Sandbox flow",
                status="active",
                actions=[_trigger()],
                draft={"actions": staged["actions"], "edges": staged["edges"]},
            )

        response, forwarded = self._test(template_id, step, staged_in)

        assert response.status_code == status, response.json()
        assert message in response.json()["detail"]
        assert forwarded == []
        assert not Integration.objects.filter(team=self.team, kind="email_sandbox").exists()
