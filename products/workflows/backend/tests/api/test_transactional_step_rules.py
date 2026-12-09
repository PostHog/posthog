from collections.abc import Callable
from copy import deepcopy
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.event_usage import EventSource
from posthog.models.scoping import team_scope

from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.messaging.backend.facade.testing import create_message_category_for_test
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.presentation.views.data_suggestion_drafts import checked_draft
from products.workflows.backend.presentation.views.hog_flow import set_workflow_enabled
from products.workflows.backend.tests.api.test_workflow_proposals import _email_action, _email_template, _trigger_action

ON_PAGEVIEW = _trigger_action()
SUPPORT_REPLY = {
    "id": "trigger_node",
    "name": "trigger_1",
    "type": "trigger",
    "config": {
        "type": "internal-event",
        "filters": {"events": [{"id": "$conversation_message_sent", "type": "events"}]},
    },
}
SUPPORT_NAME_ON_AN_ANALYTICS_EVENT = {
    **ON_PAGEVIEW,
    "config": {
        "type": "event",
        "filters": {
            "events": [{"id": "$conversation_message_sent", "name": "$conversation_message_sent", "type": "events"}]
        },
    },
}
SEND_API = {**ON_PAGEVIEW, "config": {"type": "api"}}
BATCH = {
    **ON_PAGEVIEW,
    "config": {
        "type": "batch",
        "filters": {"properties": [{"key": "email", "type": "person", "value": "a@example.com", "operator": "exact"}]},
    },
}


class TestTransactionalStepRules(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_template_to_db(MOCK_NODE_TEMPLATES[0])
        sync_template_to_db(_email_template())
        self.categories = {
            category_type: str(
                create_message_category_for_test(
                    team_id=self.team.id, key=category_type, name=category_type, category_type=category_type
                )
            )
            for category_type in ("marketing", "transactional")
        }

    def _email(self, step_id: str = "email_1", category_type: str = "transactional", **config: Any) -> dict:
        email = deepcopy(_email_action())
        email["id"] = step_id
        email["name"] = step_id
        email["config"].update(
            {"message_category_id": self.categories[category_type], "message_category_type": category_type, **config}
        )
        return email

    def _stored(self, *actions: dict, **fields: Any) -> HogFlow:
        return HogFlow.objects.create(team=self.team, name="Receipts", actions=list(actions), **fields)

    def _url(self, flow: HogFlow, suffix: str = "") -> str:
        return f"/api/projects/{self.team.id}/hog_flows/{flow.id}{suffix}"

    @parameterized.expand(
        [
            ("transactional_on_an_event", ON_PAGEVIEW, {}, 400),
            ("marketing_on_an_event", ON_PAGEVIEW, {"category_type": "marketing"}, 201),
            ("support_reply", SUPPORT_REPLY, {}, 201),
            ("support_name_on_an_analytics_event", SUPPORT_NAME_ON_AN_ANALYTICS_EVENT, {}, 400),
            ("reserved_step_id", ON_PAGEVIEW, {"category_type": "marketing", "step_id": "transactional_email"}, 400),
        ]
    )
    def test_create(self, _name: str, trigger: dict, email: dict, expected_status: int) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Receipts", "actions": [trigger, self._email(**email)]},
            format="json",
        )

        assert response.status_code == expected_status, response.json()

    @parameterized.expand([("transactional_emails",), ("transactional_email_keys",), ("transactional_push",)])
    def test_create_refuses_a_transactional_origin(self, origin_product: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Receipts", "actions": [ON_PAGEVIEW], "origin_product": origin_product},
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert response.json()["attr"] == "origin_product"

    @parameterized.expand(
        [
            ("support_reply_without_a_category", {"message_category_id": None}, 201, "transactional"),
            (
                "claimed_in_a_marketing_category",
                {"category_type": "marketing", "message_category_type": "transactional"},
                400,
                None,
            ),
            ("marketing_in_a_transactional_category", {"message_category_type": "marketing"}, 400, None),
            ("set_from_the_category", {"message_category_type": None}, 201, "transactional"),
        ]
    )
    def test_the_category_sets_the_type(
        self, _name: str, email: dict, expected_status: int, stored_type: str | None
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Support", "actions": [SUPPORT_REPLY, self._email(**email)]},
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        if stored_type:
            assert response.json()["actions"][1]["config"]["message_category_type"] == stored_type

    @parameterized.expand(
        [
            ("kept", [ON_PAGEVIEW, "email_1"], 200),
            ("added", [ON_PAGEVIEW, "email_1", "email_2"], 400),
            ("moved_to_a_batch_trigger", [BATCH, "email_1"], 400),
        ]
    )
    def test_update_keeps_only_stored_transactional_steps(
        self, _name: str, actions: list, expected_status: int
    ) -> None:
        flow = self._stored(ON_PAGEVIEW, self._email())

        response = self.client.patch(
            self._url(flow),
            {"actions": [self._email(step) if isinstance(step, str) else step for step in actions]},
            format="json",
        )

        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("event_workflow", ON_PAGEVIEW, {}, 200),
            ("support_workflow", SUPPORT_REPLY, {}, 200),
            ("broadcast", BATCH, {"origin_product": "broadcasts"}, 400),
            ("batch_workflow", BATCH, {}, 400),
        ]
    )
    def test_a_stored_transactional_step_without_a_category(
        self, _name: str, trigger: dict, fields: dict, expected_status: int
    ) -> None:
        email = self._email(message_category_id=None)
        flow = self._stored(trigger, email, **fields)

        response = self.client.patch(self._url(flow), {"actions": [trigger, email]}, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == 200:
            assert response.json()["actions"][1]["config"]["message_category_type"] == "transactional"

    def test_a_stored_step_keeps_its_category_after_the_category_turns_marketing(self) -> None:
        email = self._email(category_type="marketing", message_category_type="transactional")
        flow = self._stored(ON_PAGEVIEW, email)

        kept = self.client.patch(self._url(flow), {"actions": [ON_PAGEVIEW, email]}, format="json")
        added = self.client.patch(
            self._url(flow),
            {"actions": [ON_PAGEVIEW, email, {**email, "id": "email_2", "name": "email_2"}]},
            format="json",
        )

        assert kept.status_code == 200, kept.json()
        assert added.status_code == 400, added.json()
        flow.refresh_from_db()
        assert flow.actions[1]["config"]["message_category_id"] == self.categories["marketing"]
        assert flow.actions[1]["config"]["message_category_type"] == "transactional"

    @parameterized.expand(
        [
            ("reserved_step_of_a_send_api_workflow", SEND_API, ["transactional_email"], ["transactional_email"], 200),
            (
                "stored_extra_step_of_a_send_api_workflow",
                SEND_API,
                ["transactional_email", "receipt_2"],
                ["transactional_email", "receipt_2"],
                400,
            ),
            (
                "event_workflow_with_a_send_api_origin",
                ON_PAGEVIEW,
                ["receipt_1", "receipt_2"],
                ["receipt_1", "receipt_2"],
                200,
            ),
        ]
    )
    def test_update_of_a_workflow_with_a_send_api_origin(
        self, _name: str, trigger: dict, stored_ids: list[str], submitted_ids: list[str], expected_status: int
    ) -> None:
        flow = self._stored(
            trigger, *[self._email(step_id) for step_id in stored_ids], origin_product="transactional_emails"
        )

        response = self.client.patch(
            self._url(flow), {"actions": [trigger, *[self._email(step_id) for step_id in submitted_ids]]}, format="json"
        )

        assert response.status_code == expected_status, response.json()

    def test_create_with_a_malformed_origin_returns_400(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Receipts", "actions": [ON_PAGEVIEW, self._email()], "origin_product": ["broadcasts"]},
            format="json",
        )

        assert response.status_code == 400, response.json()

    def test_update_refuses_a_stored_transactional_step_in_a_broadcast(self) -> None:
        flow = self._stored(BATCH, self._email(), origin_product="broadcasts")

        content = self.client.patch(self._url(flow), {"actions": [BATCH, self._email()]}, format="json")
        name_only = self.client.patch(self._url(flow), {"name": "Renamed"}, format="json")
        activation = self.client.patch(self._url(flow), {"status": "active"}, format="json")

        assert content.status_code == 400, content.json()
        assert name_only.status_code == 200, name_only.json()
        assert activation.status_code == 400, activation.json()

    @parameterized.expand(
        [
            ("without_hyphens", "marketing", False, lambda category_id: category_id.replace("-", "")),
            ("in_braces", "marketing", False, lambda category_id: "{" + category_id + "}"),
            ("as_an_uppercase_urn", "marketing", False, lambda category_id: "urn:uuid:" + category_id.upper()),
            ("in_a_stored_step", "transactional", True, lambda category_id: category_id.replace("-", "")),
        ]
    )
    def test_a_step_stores_the_canonical_category_id(
        self, _name: str, category_type: str, stored: bool, spell: Callable[[str], str]
    ) -> None:
        email = self._email(category_type=category_type)
        email["config"]["message_category_id"] = spell(self.categories[category_type])
        if stored:
            flow = self._stored(ON_PAGEVIEW, deepcopy(email))
            response = self.client.patch(self._url(flow), {"actions": [ON_PAGEVIEW, email]}, format="json")
        else:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows",
                {"name": "News", "actions": [ON_PAGEVIEW, email]},
                format="json",
            )

        assert response.status_code in (200, 201), response.json()
        config = response.json()["actions"][1]["config"]
        assert (config["message_category_id"], config["message_category_type"]) == (
            self.categories[category_type],
            category_type,
        )

    @parameterized.expand(
        [
            ("unchanged", ON_PAGEVIEW, {}, {"message_category_type": None}, 200),
            ("claimed_transactional", ON_PAGEVIEW, {}, {"message_category_type": "transactional"}, 400),
            ("as_a_new_step", ON_PAGEVIEW, {}, {"step_id": "email_2", "message_category_type": None}, 400),
            (
                "with_another_transactional_category",
                ON_PAGEVIEW,
                {},
                {"message_category_id": "another", "message_category_type": None},
                400,
            ),
            ("in_a_broadcast", BATCH, {"origin_product": "broadcasts"}, {"message_category_type": None}, 400),
            ("in_a_batch_workflow", BATCH, {}, {"message_category_type": None}, 400),
        ]
    )
    def test_resave_of_a_stored_step_with_a_transactional_category_and_no_type(
        self, _name: str, trigger: dict, fields: dict, submitted: dict, expected_status: int
    ) -> None:
        flow = self._stored(trigger, self._email(message_category_type=None), **fields)
        if submitted.get("message_category_id") == "another":
            submitted = {
                **submitted,
                "message_category_id": str(
                    create_message_category_for_test(
                        team_id=self.team.id, key="another", name="another", category_type="transactional"
                    )
                ),
            }

        response = self.client.patch(self._url(flow), {"actions": [trigger, self._email(**submitted)]}, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == 200:
            flow.refresh_from_db()
            assert flow.actions[1]["config"]["message_category_id"] == self.categories["transactional"]
            assert "message_category_type" not in flow.actions[1]["config"]

    def test_activation_keeps_a_stored_step_with_a_transactional_category_and_no_type(self) -> None:
        flow = self._stored(ON_PAGEVIEW, self._email(message_category_type=None))

        response = self.client.patch(self._url(flow), {"status": "active"}, format="json")

        assert response.status_code == 200, response.json()
        flow.refresh_from_db()
        assert flow.status == "active"
        assert flow.actions[1]["config"].get("message_category_type") is None

    @parameterized.expand(
        [("same_spelling", lambda category_id: category_id), ("live_without_hyphens", lambda c: c.replace("-", ""))]
    )
    def test_publish_keeps_a_staged_edit_of_a_step_with_a_transactional_category_and_no_type(
        self, _name: str, spell_live: Callable[[str], str]
    ) -> None:
        live = self._email()
        live["config"].pop("message_category_type")
        edited = {**deepcopy(live), "name": "Receipt v2"}
        live["config"]["message_category_id"] = spell_live(live["config"]["message_category_id"])
        flow = self._stored(ON_PAGEVIEW, live, status="active", draft={"actions": [ON_PAGEVIEW, edited], "edges": []})
        with patch("products.workflows.backend.presentation.views.hog_flow.get_hog_flow_in_flight_count") as count:
            count.return_value = MagicMock(status_code=200, json=lambda: {"count": 0})
            preview = self.client.post(self._url(flow, "/publish"), {})

        response = self.client.post(
            self._url(flow, "/publish"), {"confirm": True, "confirm_token": preview.json()["confirm_token"]}
        )

        assert response.status_code == 200, response.json()
        flow.refresh_from_db()
        assert flow.actions[1]["name"] == "Receipt v2"
        assert flow.actions[1]["config"]["message_category_id"] == self.categories["transactional"]
        assert "message_category_type" not in flow.actions[1]["config"]

    @parameterized.expand([("stored_without_hyphens", False), ("sent_without_hyphens_for_a_deleted_category", True)])
    def test_a_sent_broadcast_stops_with_its_unchanged_actions_when_a_category_id_has_no_hyphens(
        self, _name: str, deleted: bool
    ) -> None:
        category_id = self.categories["marketing"]
        if deleted:
            category_id = str(
                create_message_category_for_test(team_id=self.team.id, key="old", name="old", deleted=True)
            )
        created = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {
                "name": "News",
                "actions": [BATCH, self._email(category_type="marketing", message_category_id=category_id)],
            },
            format="json",
        )
        assert created.status_code == 201, created.json()
        flow = HogFlow.objects.get(pk=created.json()["id"])
        if not deleted:
            flow.actions[1]["config"]["message_category_id"] = category_id.replace("-", "")
        flow.origin_product = "broadcasts"
        flow.status = "active"
        flow.save(update_fields=["actions", "origin_product", "status"])
        with patch(
            "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
        ):
            HogFlowBatchJob.objects.create(team=self.team, hog_flow=flow, status="completed", filters={}, variables={})
        loaded = self.client.get(self._url(flow)).json()
        loaded["actions"][1]["config"]["message_category_id"] = category_id.replace("-", "")

        response = self.client.patch(
            self._url(flow), {"status": "draft", "actions": loaded["actions"], "edges": loaded["edges"]}, format="json"
        )

        assert response.status_code == 200, response.json()
        flow.refresh_from_db()
        assert flow.actions[1]["config"]["message_category_id"] == category_id

    def test_a_staged_draft_cannot_add_a_transactional_step(self) -> None:
        flow = self._stored(ON_PAGEVIEW, self._email("email_1", "marketing"), status="active")

        response = self.client.patch(
            self._url(flow), {"actions": [ON_PAGEVIEW, self._email()], "stage_draft": True}, format="json"
        )

        assert response.status_code == 400, response.json()
        flow.refresh_from_db()
        assert flow.draft is None

    def test_the_graph_endpoint_cannot_add_a_transactional_step(self) -> None:
        flow = self._stored(ON_PAGEVIEW, self._email("email_1", "marketing"))

        response = self.client.patch(
            self._url(flow, "/graph"),
            {"operations": [{"op": "add_action", "action": self._email("email_2")}]},
            format="json",
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        assert response.status_code == 400, response.json()

    @parameterized.expand(
        [
            ("moves_a_stored_step_to_a_batch_trigger", "transactional", [BATCH, "transactional"]),
            ("gets_its_type_from_the_category", "marketing", [ON_PAGEVIEW, None]),
        ]
    )
    def test_publish_refuses_a_new_transactional_step(self, _name: str, live_type: str, draft: list) -> None:
        email = {"transactional": self._email(), None: self._email(message_category_type=None)}
        flow = self._stored(
            ON_PAGEVIEW,
            self._email(category_type=live_type),
            status="active",
            draft={"actions": [draft[0], email[draft[1]]], "edges": []},
        )
        with patch("products.workflows.backend.presentation.views.hog_flow.get_hog_flow_in_flight_count") as count:
            count.return_value = MagicMock(status_code=200, json=lambda: {"count": 0})
            preview = self.client.post(self._url(flow, "/publish"), {})

        response = self.client.post(
            self._url(flow, "/publish"), {"confirm": True, "confirm_token": preview.json()["confirm_token"]}
        )

        assert response.status_code == 400, response.json()
        flow.refresh_from_db()
        assert flow.trigger.get("type") != "batch"

    def test_a_restored_revision_cannot_bring_back_a_transactional_step(self) -> None:
        flow = self._stored(ON_PAGEVIEW, self._email("email_1", "marketing"), status="active")
        with team_scope(self.team.id):
            HogFlowRevision.objects.create(
                team=self.team, hog_flow=flow, version=0, content={"actions": [ON_PAGEVIEW, self._email()], "edges": []}
            )

        response = self.client.post(self._url(flow, "/revisions/0/restore"), {})

        assert response.status_code == 400, response.json()
        flow.refresh_from_db()
        assert flow.draft is None

    def test_enabling_from_a_tool_refuses_a_broadcast_with_a_transactional_step(self) -> None:
        flow = self._stored(BATCH, self._email(), origin_product="broadcasts")

        with self.assertRaises(ValidationError):
            set_workflow_enabled(team_id=self.team.id, user_id=self.user.id, workflow_id=flow.id, enabled=True)

        flow.refresh_from_db()
        assert flow.status == "draft"

    def test_a_suggested_draft_cannot_carry_a_transactional_step(self) -> None:
        with self.assertRaises(ValidationError):
            checked_draft(
                self.team,
                {"name": "Receipts", "actions": [ON_PAGEVIEW, self._email()], "edges": []},
                EventSource.WEB,
            )
