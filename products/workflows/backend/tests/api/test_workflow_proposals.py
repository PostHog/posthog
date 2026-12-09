import json
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.api.app_metrics2 import AppMetricsTotalsResponse
from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import Integration
from posthog.models.messaging import MessagingRecord, get_email_hash
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.scoping import team_scope
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.messaging.backend.facade.testing import create_message_category_for_test
from products.notifications.backend.facade.testing import stored_notification_for_resource
from products.signals.backend.models import SignalScoutConfig
from products.skills.backend.models.skills import LLMSkill
from products.workflows.backend.facade.sandbox_email import SANDBOX_SENDER_ADOPTION_FLAG
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_optimization import HogFlowOptimization
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.models.workflow_proposal import WorkflowProposal
from products.workflows.backend.presentation.views.hog_flow import DRAFT_CONTENT_FIELDS
from products.workflows.backend.services.workflow_proposals import proposal_outcome, runs_settled_before

webhook_template = MOCK_NODE_TEMPLATES[0]


CONVERSION_GOAL = {
    "window": "7d",
    "events": [{"filters": {"events": [{"id": "purchase", "name": "purchase", "type": "events", "order": 0}]}}],
}
CONVERSION_EVIDENCE = {"metric": "conversion_by_start", "current_value": 0.2, "n": 25, "unit": "rate", "guardrails": []}


def _conversion_evidence(**overrides: Any) -> dict:
    # A day that has settled for the 7 day window in CONVERSION_GOAL.
    end = timezone.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=8)
    window = f"{(end - timedelta(days=1)).isoformat()}/{end.isoformat()}"
    return {**CONVERSION_EVIDENCE, "window": window, **overrides}


@contextmanager
def _filed_sample(runs: int = 25, sends: int = 25) -> Iterator[None]:
    # Every send untracked, because conversion is read whether or not the email records opens.
    with (
        patch(
            "products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals",
            return_value=AppMetricsTotalsResponse(totals={"email_sent": sends, "email_untracked": sends}),
        ),
        patch(
            "products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals_by_source",
            side_effect=lambda **kwargs: {
                source: {"conversion_by_start": 1, "triggered": runs} for source in kwargs["app_source_ids"]
            },
        ),
    ):
        yield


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


def _email_template() -> dict:
    template = deepcopy(webhook_template)
    template["id"] = "template-email"
    template["name"] = "Email"
    template["inputs_schema"] = [
        {"key": "email", "type": "native_email", "label": "Email", "required": True, "templating": "liquid"}
    ]
    return template


def _email_action() -> dict:
    return {
        "id": "email_1",
        "name": "email_1",
        "type": "function_email",
        "config": {
            "template_id": "template-email",
            "inputs": {
                "email": {
                    "value": {
                        "to": "{{ person.properties.email }}",
                        "from": "noreply@example.com",
                        "subject": "Hello",
                        "html": "<p>Hello</p>",
                    },
                    "templating": "liquid",
                }
            },
        },
    }


class TestRunsSettledBefore(SimpleTestCase):
    @parameterized.expand(
        [
            ("floors_to_the_hour_after_the_queue_allowance", {"window": "5m"}, "2026-12-10T09:00:00Z"),
            ("steps_back_one_window", {"window": "7d"}, "2026-12-03T09:00:00Z"),
            ("a_workflow_with_no_window_gets_the_worker_default", {"events": []}, "2026-09-11T09:00:00Z"),
            ("no_goal_gets_the_worker_default", None, "2026-09-11T09:00:00Z"),
        ]
    )
    def test_runs_settled_before(self, _name: str, conversion: dict | None, expected: str) -> None:
        now = datetime(2026, 12, 10, 10, 30, tzinfo=UTC)
        assert runs_settled_before(conversion, now) == datetime.fromisoformat(expected)


def _webhook_action(action_id: str = "action_1", url: str = "https://example.com") -> dict:
    return {
        "id": action_id,
        "name": action_id,
        "type": "function",
        "config": {"template_id": "template-webhook", "inputs": {"url": {"value": url}}},
    }


class TestWorkflowProposals(APIBaseTest):
    def setUp(self):
        super().setUp()
        sync_template_to_db(webhook_template)
        sync_template_to_db(_email_template())
        # Filing needs the scout's own scope, which no session carries.
        self.producer_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="producer",
            user=self.user,
            secure_value=hash_key_value(self.producer_key),
            scopes=["hog_flow:read", "hog_flow_proposal:write"],
        )

    def _optimize(self, flow_id: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization", {"enabled": True}, format="json"
        )
        assert response.status_code == 200, response.json()

    def _create_active_flow(
        self, optimize: bool = True, team_id: int | None = None, conversion: dict | None = None
    ) -> str:
        team_id = team_id or self.team.id
        create = self.client.post(
            f"/api/projects/{team_id}/hog_flows",
            {
                "name": "Proposal Flow",
                "actions": [_trigger_action(), _webhook_action(), _email_action()],
                **({"conversion": conversion} if conversion else {}),
            },
            format="json",
        )
        assert create.status_code == 201, create.json()
        flow_id = create.json()["id"]
        activate = self.client.patch(f"/api/projects/{team_id}/hog_flows/{flow_id}", {"status": "active"})
        assert activate.status_code == 200, activate.json()
        if optimize:
            self._optimize(flow_id)
        return flow_id

    def _propose(self, flow_id: str, user_agent: str | None = None, expected_status: int = 201, **overrides) -> dict:
        payload = {
            "title": "Point the webhook somewhere that answers",
            "rationale": "Every call to the current URL failed over the last week.",
            "content": {"actions": [_trigger_action(), _webhook_action(url="https://proposed.example.com")]},
            "evidence": {
                "metric": "failure rate",
                "current_value": 1.0,
                "target_value": 0.0,
                "window": "-7d",
                "n": 240,
                "unit": "rate",
                "guardrails": [{"metric": "complaint rate", "value": 0.0, "n": 240, "unit": "rate"}],
            },
            **overrides,
        }
        if "base_version" not in payload:
            live = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}")
            payload["base_version"] = live.json()["version"]
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            payload,
            format="json",
            headers={
                "authorization": f"Bearer {self.producer_key}",
                **({"user-agent": user_agent} if user_agent else {}),
            },
        )
        assert response.status_code == expected_status, response.json()
        return response.json()

    def _publish(self, flow_id: str):
        with patch("products.workflows.backend.presentation.views.hog_flow.get_hog_flow_in_flight_count") as mock_count:
            mock_count.return_value = MagicMock(
                status_code=200, json=lambda: {"count": 0, "by_action": {}, "position_unknown": 0}
            )
            preview = self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/publish", {})
        assert preview.status_code == 200, preview.json()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/publish",
            {"confirm": True, "confirm_token": preview.json()["confirm_token"]},
        )
        assert response.status_code == 200, response.json()
        return response

    def _transactional_email(self) -> dict:
        category_id = create_message_category_for_test(
            team_id=self.team.id, key="receipts", name="Receipts", category_type="transactional"
        )
        email = _email_action()
        email["config"].update(message_category_id=str(category_id), message_category_type="transactional")
        return email

    def test_a_suggestion_cannot_make_an_email_transactional(self):
        flow_id = self._create_active_flow()

        self._propose(
            flow_id,
            expected_status=400,
            content={"actions": [_trigger_action(), _webhook_action(), self._transactional_email()]},
        )

    def test_approving_a_suggestion_refuses_a_transactional_email_it_carries(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        with team_scope(self.team.id):
            WorkflowProposal.objects.filter(id=proposal["id"]).update(
                content={"actions": [_trigger_action(), _webhook_action(), self._transactional_email()]}
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {}
        )

        assert response.status_code == 400, response.json()
        assert HogFlow.objects.get(pk=flow_id).draft is None

    def test_approve_stages_a_full_draft_and_leaves_live_alone(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {}
        )
        assert response.status_code == 200, response.json()
        assert response.json()["status"] == "approved"

        flow = HogFlow.objects.get(id=flow_id)
        assert flow.actions[1]["config"]["inputs"]["url"]["value"] == "https://example.com"
        assert flow.version == 1
        draft = flow.draft
        assert draft is not None
        assert set(draft.keys()) == set(DRAFT_CONTENT_FIELDS)
        assert draft["actions"][1]["config"]["inputs"]["url"]["value"] == "https://proposed.example.com"

    def test_publish_marks_the_approved_proposal_applied(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})

        self._publish(flow_id)

        stored = WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"])
        assert stored.status == "applied"
        assert HogFlow.objects.get(id=flow_id).version == 2
        assert stored.applied_version == 2

    def test_only_the_suggestion_still_staged_is_recorded_as_applied(self):
        flow_id = self._create_active_flow()
        first = self._propose(flow_id, source_id="stub:first")
        second = self._propose(
            flow_id,
            source_id="stub:second",
            content={"actions": [_trigger_action(), _webhook_action(url="https://second.example.com")]},
        )

        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{first['id']}/approve/", {})
        approve_second = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{second['id']}/approve/", {"overwrite": True}
        )
        assert approve_second.status_code == 200, approve_second.json()

        self._publish(flow_id)

        assert WorkflowProposal.objects.for_team(self.team.id).get(id=second["id"]).status == "applied"
        replaced = WorkflowProposal.objects.for_team(self.team.id).get(id=first["id"])
        assert replaced.status == "suggested"
        assert replaced.applied_version is None
        assert HogFlow.objects.get(id=flow_id).actions[1]["config"]["inputs"]["url"]["value"] == (
            "https://second.example.com"
        )

    def test_discarding_the_draft_returns_the_suggestion_to_the_queue(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})

        discard = self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/discard_draft", {})
        assert discard.status_code == 200, discard.json()

        stored = WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"])
        assert stored.status == "suggested"
        assert stored.resolved_at is None

        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "update_action", "id": "action_1", "patch": {"name": "renamed"}}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)
        assert WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"]).status == "suggested"

    def _edit_the_webhook_step_and_publish(self, flow_id: str) -> None:
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {
                "operations": [
                    {
                        "op": "update_action",
                        "id": "action_1",
                        "patch": {
                            "name": "renamed",
                            "config": {"inputs": {"url": {"value": "https://moved.example.com"}}},
                        },
                    }
                ]
            },
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

    def test_a_suggestion_is_refused_once_someone_edits_the_step_it_changes(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            content={"actions": [_webhook_action(url="https://proposed.example.com")]},
            source_id="stale:actions",
        )
        self._edit_the_webhook_step_and_publish(flow_id)

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {"overwrite": True}
        )

        assert response.status_code == 409, response.json()
        assert response.json()["code"] == "proposal_out_of_date"
        assert HogFlow.objects.get(id=flow_id).draft is None

    def test_a_variables_suggestion_is_refused_after_any_publish(self):
        # Variables replace the whole list, so there is nothing to merge onto and an edit
        # anywhere in the workflow puts the suggestion out of date.
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            content={"variables": [{"key": "greeting", "type": "string", "default": "hi"}]},
            source_id="stale:variables",
        )
        self._edit_the_webhook_step_and_publish(flow_id)

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {"overwrite": True}
        )

        assert response.status_code == 409, response.json()
        assert response.json()["code"] == "proposal_out_of_date"
        assert HogFlow.objects.get(id=flow_id).draft is None

    @parameterized.expand([("below the first version", 0), ("far below", -1000000000), ("beyond the live one", 99)])
    def test_a_base_version_the_workflow_never_had_is_refused(self, _name: str, base_version: int):
        # The outcome card reads every version between the base and the live one, so an unreal base
        # would make that span unbounded.
        flow_id = self._create_active_flow()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "Shorten the subject",
                "rationale": "Opens are low.",
                "content": {"exit_condition": "exit_only_at_end"},
                "base_version": base_version,
                "evidence": {
                    "metric": "email open rate",
                    "current_value": 0.07,
                    "unit": "rate",
                    "n": 120,
                    "guardrails": [],
                },
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )

        assert response.status_code == 400, response.json()
        assert "base_version" in str(response.json())

    def test_a_secret_input_in_a_patch_is_not_stored(self):
        # The patch carries no template_id, so the secret is only knowable from the step it patches.
        secret_template = {
            **webhook_template,
            "id": "template-webhook-secret",
            "inputs_schema": [
                *(webhook_template.get("inputs_schema") or []),
                {"key": "api_key", "type": "string", "secret": True},
            ],
        }
        sync_template_to_db(secret_template)
        flow_id = self._create_active_flow()
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {
                "operations": [
                    {
                        "op": "update_action",
                        "id": "action_1",
                        "patch": {"config": {"template_id": "template-webhook-secret"}},
                    }
                ]
            },
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        proposal = self._propose(
            flow_id,
            content={
                "actions": [{"id": "action_1", "config": {"inputs": {"api_key": {"value": "sk-live-not-a-real-key"}}}}]
            },
        )

        stored = WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"])
        assert "api_key" not in stored.content["actions"][0]["config"]["inputs"]
        assert "sk-live-not-a-real-key" not in json.dumps(proposal)

    def test_a_secret_on_a_step_the_suggestion_adds_is_not_returned(self):
        secret_template = {
            **webhook_template,
            "id": "template-webhook-secret",
            "inputs_schema": [
                *(webhook_template.get("inputs_schema") or []),
                {"key": "api_key", "type": "string", "secret": True},
            ],
        }
        sync_template_to_db(secret_template)
        flow_id = self._create_active_flow()
        flow = HogFlow.objects.get(pk=flow_id)
        draft_step = {
            "id": "action_draft",
            "name": "action_draft",
            "type": "function",
            "config": {
                "template_id": "template-webhook-secret",
                "inputs": {"url": {"value": "https://example.com"}},
            },
        }
        flow.draft = {"actions": [_trigger_action(), _webhook_action(), draft_step]}
        flow.draft_encrypted_inputs = {"action_draft": {"api_key": {"value": "sk-live-not-a-real-key"}}}
        flow.save(update_fields=["draft", "draft_encrypted_inputs"])

        live = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}").json()
        edges = [*(live.get("edges") or []), {"from": "action_1", "to": "action_draft", "type": "continue"}]

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "Point the webhook somewhere that answers",
                "rationale": "Every call to the current URL failed over the last week.",
                "base_version": flow.version,
                "content": {
                    "actions": [
                        {
                            **draft_step,
                            "config": {
                                "template_id": "template-webhook-secret",
                                "inputs": {
                                    "url": {"value": "https://example.com"},
                                    "api_key": {"secret": True},
                                },
                            },
                        }
                    ],
                    "edges": edges,
                },
                "evidence": {
                    "metric": "failure rate",
                    "current_value": 1.0,
                    "n": 240,
                    "unit": "rate",
                    "guardrails": [{"metric": "complaint rate", "value": 0.0, "n": 240, "unit": "rate"}],
                },
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )

        assert response.status_code == 201, response.json()
        assert "sk-live-not-a-real-key" not in json.dumps(response.json())
        stored = WorkflowProposal.objects.for_team(self.team.id).get(id=response.json()["id"])
        assert "sk-live-not-a-real-key" not in json.dumps(stored.content)

    def test_a_value_the_serializer_rewrites_is_stored_the_way_it_will_publish(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            content={"actions": [{"id": "action_1", "output_variable": "result"}]},
        )

        stored = WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"])
        assert stored.content["actions"][0]["output_variable"] == {"key": "result"}

        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)

        outcome = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
        ).json()
        # The publish wrote the coerced shape, so the change has to read as still in its own version.
        assert outcome["change_ended_at_version"] is None, outcome
        assert [version["version"] for version in outcome["versions"] if version["applied"]] == [2], outcome

    def test_a_field_the_merge_replaces_is_compared_whole(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            content={
                "conversion": {
                    "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events"}]},
                    "window": "7d",
                }
            },
            base_version=1,
        )
        # The person changes a key the suggestion does not name; replacing the value would drop it.
        patched = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}",
            {
                "conversion": {
                    "filters": {"events": [{"id": "$identify", "name": "$identify", "type": "events"}]},
                    "window": "30d",
                }
            },
            format="json",
        )
        assert patched.status_code == 200, patched.json()

        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {"overwrite": True}
        )

        assert approve.status_code == 409, approve.json()
        assert approve.json()["code"] == "proposal_out_of_date"

    def test_a_field_change_is_refused_once_that_field_moved(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id, content={"exit_condition": "exit_only_at_end"}, source_id="scalar", base_version=1
        )
        patched = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}",
            {"exit_condition": "exit_on_trigger_not_matched"},
            format="json",
        )
        assert patched.status_code == 200, patched.json()
        assert patched.json()["version"] == 2

        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/").json()["results"]
        assert [item["is_stale"] for item in listed] == [True]
        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {"overwrite": True}
        )
        assert approve.status_code == 409, approve.json()
        assert approve.json()["code"] == "proposal_out_of_date"
        assert HogFlow.objects.get(id=flow_id).exit_condition == "exit_on_trigger_not_matched"
        assert HogFlow.objects.get(id=flow_id).draft is None
        rejected = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/reject/", {}
        )
        assert rejected.status_code == 200, rejected.json()
        assert rejected.json()["is_stale"] is True

    def test_a_field_change_still_approves_after_an_edit_elsewhere(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id, content={"exit_condition": "exit_only_at_end"}, source_id="scalar", base_version=1
        )
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "update_action", "id": "action_1", "patch": {"name": "renamed"}}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/").json()["results"]
        assert [item["is_stale"] for item in listed] == [False]
        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {"overwrite": True}
        )
        assert approve.status_code == 200, approve.json()
        draft = HogFlow.objects.get(id=flow_id).draft
        assert draft is not None
        assert draft["exit_condition"] == "exit_only_at_end"
        assert {action["name"] for action in draft["actions"]} >= {"renamed"}

    def test_the_workflow_list_counts_what_is_waiting(self):
        flow_id = self._create_active_flow()
        other_id = self._create_active_flow()
        self._propose(flow_id, source_id="waiting:1")
        self._propose(flow_id, source_id="waiting:2")
        rejected = self._propose(flow_id, source_id="waiting:3")
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{rejected['id']}/reject/", {})

        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows/?suggestions_first=true").json()["results"]
        # Something waiting on a person sorts above the workflow edited most recently, but only for
        # the page that asks: every other reader keeps recency.
        assert listed[0]["id"] == flow_id
        recency = self.client.get(f"/api/projects/{self.team.id}/hog_flows/").json()["results"]
        assert recency[0]["id"] == other_id
        counts = {item["id"]: item["pending_suggestions"] for item in listed}
        assert counts[flow_id] == 2
        assert counts[other_id] == 0
        # A workflow with suggestions on but none waiting still reads as self-improving in the list.
        enabled = {item["id"]: item["suggestions_enabled"] for item in listed}
        assert enabled[flow_id] is True
        assert enabled[other_id] is True
        detail = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}").json()
        assert "pending_suggestions" not in detail

    def test_the_evidence_step_must_be_one_the_workflow_has(self):
        flow_id = self._create_active_flow()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "x",
                "rationale": "y",
                "content": {"exit_condition": "exit_only_at_end"},
                "step_id": "ghost_step",
                "base_version": 1,
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )
        assert response.status_code == 400, response.json()
        assert "step_id" in str(response.json())
        assert WorkflowProposal.objects.for_team(self.team.id).count() == 0

    def test_a_workflow_that_is_not_live_cannot_be_opted_in_or_suggested_against(self):
        flow_id = self._create_active_flow()
        disabled = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": "draft"})
        assert disabled.status_code == 200, disabled.json()

        suggested = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {"title": "x", "rationale": "y", "content": {"exit_condition": "exit_only_at_end"}, "base_version": 1},
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )
        assert suggested.status_code == 409, suggested.json()
        assert suggested.json()["code"] == "workflow_not_live"
        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows/?optimization_enabled=true").json()
        assert flow_id not in {item["id"] for item in listed["results"]}

        turned_on = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization", {"enabled": True}, format="json"
        )
        assert turned_on.status_code == 409, turned_on.json()
        assert turned_on.json()["code"] == "workflow_not_live"

    def test_a_workflow_with_no_published_email_step_can_be_opted_out_but_not_back_in(self):
        flow_id = self._create_active_flow()
        HogFlow.objects.filter(id=flow_id).update(
            actions=[_trigger_action(), _webhook_action()],
            draft={"actions": [_trigger_action(), _webhook_action(), _email_action()]},
        )
        url = f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization"

        turned_off = self.client.post(url, {"enabled": False}, format="json")
        assert turned_off.status_code == 200, turned_off.json()
        assert turned_off.json()["enabled"] is False

        turned_on = self.client.post(url, {"enabled": True}, format="json")
        assert turned_on.status_code == 409, turned_on.json()
        assert turned_on.json()["code"] == "workflow_has_no_email_step"
        assert HogFlowOptimization.objects.for_team(self.team.id).get(hog_flow_id=flow_id).enabled is False

    def test_a_workflow_nobody_opted_in_is_not_suggested_against(self):
        flow_id = self._create_active_flow()
        self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization", {"enabled": False}, format="json"
        )

        refused = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "x",
                "rationale": "y",
                "content": {"actions": [_trigger_action(), _webhook_action()]},
                "evidence": {
                    "metric": "email open rate",
                    "current_value": 0.1,
                    "unit": "rate",
                    "n": 100,
                    "guardrails": [],
                },
                "base_version": 1,
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )
        assert refused.status_code == 409, refused.json()
        assert refused.json()["code"] == "workflow_not_optimized"
        assert WorkflowProposal.objects.for_team(self.team.id).count() == 0

    def _suggestions_scout(self) -> SignalScoutConfig | None:
        return SignalScoutConfig.objects.for_team(self.team.id).filter(skill_name="signals-scout-workflows").first()

    def _toggle(
        self,
        flow_id: str,
        enabled: bool,
        headers: dict | None = None,
        team_id: int | None = None,
        expected_status: int = 200,
    ) -> dict:
        response = self.client.post(
            f"/api/projects/{team_id or self.team.id}/hog_flows/{flow_id}/optimization",
            {"enabled": enabled},
            format="json",
            headers=headers or {},
        )
        assert response.status_code == expected_status, response.json()
        return response.json()

    def test_suggestions_scout_runs_while_any_workflow_asks_for_suggestions(self):
        first, second = self._create_active_flow(optimize=False), self._create_active_flow(optimize=False)
        assert self._suggestions_scout() is None

        self._toggle(first, True)
        scout = self._suggestions_scout()
        assert scout is not None
        assert (scout.enabled, scout.write_scopes, scout.enabled_by_id) == (
            True,
            ["hog_flow_proposal:write", "notebook:write"],
            self.user.id,
        )

        self._toggle(second, True)
        self._toggle(first, False)
        assert self._suggestions_scout() is not None

        self._toggle(second, False)
        assert self._suggestions_scout() is None

    @parameterized.expand([("emitting", True, "running"), ("in dry run", False, "dry_run")])
    def test_a_scout_a_person_set_up_gains_the_suggestion_grant_and_outlives_the_opt_out(
        self, _name: str, emit: bool, scout_status: str
    ):
        flow_id = self._create_active_flow(optimize=False)
        SignalScoutConfig.objects.for_team(self.team.id).create(
            team=self.team,
            skill_name="signals-scout-workflows",
            enabled=True,
            emit=emit,
            write_scopes=["notebook:write"],
            created_by=self.user,
            enabled_by=self.user,
        )

        response = self._toggle(flow_id, True)
        scout = self._suggestions_scout()

        assert response["scout_status"] == scout_status
        assert scout is not None and scout.write_scopes == ["hog_flow_proposal:write", "notebook:write"]

        self._toggle(flow_id, False)
        assert self._suggestions_scout() is not None

    @parameterized.expand(
        [
            ("paused by a person", "paused", "paused_by_user"),
            ("paused by the system", "system_paused", "paused_by_system"),
            ("a member widening another person's scout", "widen", "running"),
            ("api key without the proposal scope turning one off", "key_off", "not_running"),
        ]
    )
    def test_suggestions_scout_gains_no_grant(self, _name: str, case: str, scout_status: str):
        flow_team_id = self.team.id
        flow_id = self._create_active_flow(optimize=False, team_id=flow_team_id)
        headers: dict = {}
        enabled = True
        if case == "paused":
            SignalScoutConfig.objects.for_team(self.team.id).create(
                team=self.team, skill_name="signals-scout-workflows", enabled=False
            )
        elif case == "system_paused":
            SignalScoutConfig.objects.for_team(self.team.id).create(
                team=self.team,
                skill_name="signals-scout-workflows",
                source_product="workflows",
                status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
                pause_reason=SignalScoutConfig.PauseReason.REPEATED_FAILURES,
            )
        elif case == "widen":
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            other = User.objects.create_and_join(self.organization, "other@example.com", None)
            SignalScoutConfig.objects.for_team(self.team.id).create(
                team=self.team,
                skill_name="signals-scout-workflows",
                source_product="workflows",
                enabled=True,
                created_by=other,
                enabled_by=other,
            )
        elif case == "key_off":
            key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="toggle", user=self.user, secure_value=hash_key_value(key), scopes=["hog_flow:write"]
            )
            headers = {"authorization": f"Bearer {key}"}
            for flow in (flow_id, self._create_active_flow(optimize=False)):
                HogFlowOptimization.objects.for_team(self.team.id).create(hog_flow_id=flow, enabled=True)
            enabled = False
            self.client.logout()

        original_check = UserAccessControl.check_access_level_for_resource
        with (
            patch(
                "products.signals.backend.scout_harness.team_limits.max_enabled_scouts_for_team",
                return_value=0 if case == "at_cap" else 100,
            ),
            patch.object(
                UserAccessControl,
                "check_access_level_for_resource",
                autospec=True,
                side_effect=lambda uac, resource, *args, **kwargs: (
                    resource != "llm_skill"
                    if case == "no_skill_access"
                    else original_check(uac, resource, *args, **kwargs)
                ),
            ),
        ):
            response = self._toggle(flow_id, enabled, headers, team_id=flow_team_id)

        scout = self._suggestions_scout()
        assert scout is None or "hog_flow_proposal:write" not in scout.write_scopes
        assert response["scout_status"] == scout_status
        if case == "system_paused":
            assert scout is not None and scout.status == SignalScoutConfig.Status.PAUSED_BY_SYSTEM

    @parameterized.expand(
        [
            ("too few sends", True, (12, 0), 72, 72, False, 12),
            ("untracked sends do not count", True, (25, 10), 72, 72, False, 15),
            ("a version live under two days", True, (30, 0), 24, 24, False, 30),
            ("a draft activated under two days ago", True, (30, 0), 72, 24, False, 30),
            ("enough sends on a settled version", True, (30, 0), 72, 72, True, 30),
            ("too few sends before suggestions are on", False, (4, 0), 72, 72, False, 4),
            ("untracked sends count with a readable goal", True, (25, 25), 72, 72, True, 0, CONVERSION_GOAL),
            ("a goal does not lift too few sends", True, (12, 12), 72, 72, False, 0, CONVERSION_GOAL),
            ("a goal too long to read", True, (25, 25), 72, 72, False, 0, {**CONVERSION_GOAL, "window": "60d"}),
        ]
    )
    def test_optimization_reports_the_sample_floor_of_the_live_version(
        self,
        _name: str,
        optimize: bool,
        sends: tuple[int, int],
        hours_since_created: int,
        hours_since_first_send: int,
        reached: bool,
        tracked_sends: int,
        conversion: dict | None = None,
    ):
        flow_id = self._create_active_flow(optimize=optimize, conversion=conversion)
        flow = HogFlow.objects.get(pk=flow_id)
        now = timezone.now() + timedelta(hours=hours_since_created)
        first_send = now - timedelta(hours=hours_since_first_send)
        with (
            time_machine.travel(now, tick=False),
            patch("products.workflows.backend.services.suggestions_scout.sync_execute") as mock_execute,
        ):
            mock_execute.return_value = [("email_1", *sends, first_send)]
            response = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization")

        assert response.status_code == 200, response.json()
        sample = response.json()["sample"]
        assert (sample["reached"], sample["tracked_sends"], sample["sends"], sample["required_sends"]) == (
            reached,
            tracked_sends,
            sends[0],
            20,
        )
        assert sample["reads_conversion"] == (conversion == CONVERSION_GOAL)
        args = mock_execute.call_args.args[1]
        assert (args["app_source_id"], args["step_ids"]) == (f"{flow_id}/{flow.version}", ["email_1"])

    @parameterized.expand(
        [
            ("a scout that never ran", None, None, None, 0, None, None),
            ("a scout on its daily interval", 6, None, None, 0, 6, 18),
            ("a pre-check that skipped after the last run", 30, 2, None, 0, 2, -6),
            ("a scout on a cron schedule", 6, None, "0 9 * * *", 0, 6, None),
            ("a scout backing off", 6, None, None, 2, 6, None),
        ]
    )
    def test_optimization_reports_when_the_scout_checks(
        self,
        _name: str,
        run_hours_ago: int | None,
        precheck_hours_ago: int | None,
        cron: str | None,
        backoff_level: int,
        last_checked_hours_ago: int | None,
        next_check_in_hours: int | None,
    ):
        flow_id = self._create_active_flow()
        now = timezone.now().replace(microsecond=0)

        def iso(moment: datetime | None) -> str | None:
            return moment.isoformat().replace("+00:00", "Z") if moment else None

        def hours_ago(hours: int | None) -> datetime | None:
            return None if hours is None else now - timedelta(hours=hours)

        SignalScoutConfig.objects.for_team(self.team.id).filter(skill_name="signals-scout-workflows").update(
            last_run_at=hours_ago(run_hours_ago),
            last_precheck_at=hours_ago(precheck_hours_ago),
            run_cron_schedule=cron,
            run_interval_minutes=1440,
            background_backoff_level=backoff_level,
        )

        with patch("products.workflows.backend.services.suggestions_scout.sync_execute", return_value=[]):
            response = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization")

        assert response.status_code == 200, response.json()
        schedule = response.json()["schedule"]
        next_check = None if next_check_in_hours is None else now + timedelta(hours=next_check_in_hours)
        assert [schedule["last_checked_at"], schedule["next_check_at"]] == [
            iso(hours_ago(last_checked_hours_ago)),
            iso(next_check),
        ]

    @parameterized.expand(
        [("scout in dry run", {"emit": False}), ("scout paused", {"enabled": False, "status": "paused_by_user"})]
    )
    def test_optimization_skips_the_sample_when_no_suggestion_could_be_filed(self, _name: str, scout_change: dict):
        flow_id = self._create_active_flow()
        SignalScoutConfig.objects.for_team(self.team.id).filter(skill_name="signals-scout-workflows").update(
            **scout_change
        )

        with patch("products.workflows.backend.services.suggestions_scout.sync_execute") as mock_execute:
            response = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization")

        assert response.status_code == 200, response.json()
        assert (response.json()["sample"], response.json()["schedule"]) == (None, None)
        mock_execute.assert_not_called()

    @parameterized.expand(
        [
            ("a project at its enabled-scout limit", "at_cap", "already runs as many scouts"),
            ("a person without editor access to skills", "no_skill_access", "editor access to skills"),
            ("an organization that has not approved AI", "ai_not_approved", "approved AI data processing"),
            ("a member when a teammate wrote the scout skill", "other_author", "person who wrote"),
            ("api key without the proposal scope", "key_on", "hog_flow_proposal:write"),
            ("api key limited to a child environment", "child_key", "hog_flow_proposal:write"),
        ]
    )
    def test_turning_suggestions_on_is_refused_when_no_scout_could_run(self, _name: str, case: str, message: str):
        flow_team_id = self.team.id
        if case == "child_key":
            flow_team_id = Team.objects.create(organization=self.organization, name="child", parent_team=self.team).id
        flow_id = self._create_active_flow(optimize=False, team_id=flow_team_id)
        headers: dict = {}
        if case == "ai_not_approved":
            self.organization.is_ai_data_processing_approved = False
            self.organization.save()
        elif case == "other_author":
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            author = User.objects.create_and_join(
                self.organization, "author@example.com", None, level=OrganizationMembership.Level.ADMIN
            )
            LLMSkill.objects.create(
                team=self.team, name="signals-scout-workflows", description="d", body="b", created_by=author
            )
        elif case in ("key_on", "child_key"):
            key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="toggle",
                user=self.user,
                secure_value=hash_key_value(key),
                scopes=["*"] if case == "child_key" else ["hog_flow:write"],
                scoped_teams=[flow_team_id] if case == "child_key" else None,
            )
            headers = {"authorization": f"Bearer {key}"}
            self.client.logout()

        original_check = UserAccessControl.check_access_level_for_resource
        with (
            patch(
                "products.signals.backend.scout_harness.team_limits.max_enabled_scouts_for_team",
                return_value=0 if case == "at_cap" else 100,
            ),
            patch.object(
                UserAccessControl,
                "check_access_level_for_resource",
                autospec=True,
                side_effect=lambda uac, resource, *args, **kwargs: (
                    resource != "llm_skill"
                    if case == "no_skill_access"
                    else original_check(uac, resource, *args, **kwargs)
                ),
            ),
        ):
            response = self._toggle(flow_id, True, headers, team_id=flow_team_id, expected_status=400)

        assert message in response["detail"]
        assert not HogFlowOptimization.objects.unscoped().filter(hog_flow_id=flow_id, enabled=True).exists()
        assert self._suggestions_scout() is None

    @parameterized.expand(
        [
            ("a pause by a person", {"status": SignalScoutConfig.Status.PAUSED_BY_USER}),
            (
                "a pause by the system",
                {
                    "status": SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
                    "pause_reason": SignalScoutConfig.PauseReason.REPEATED_FAILURES,
                },
            ),
            ("a lifecycle lock", {"lifecycle_locked": True}),
        ]
    )
    def test_suggestions_scout_keeps_its_settings_across_opt_out(self, _name: str, kept: dict):
        flow_id = self._create_active_flow(optimize=False)
        self._toggle(flow_id, True)
        scout = self._suggestions_scout()
        assert scout is not None
        for field, value in kept.items():
            setattr(scout, field, value)
        scout.save(update_fields=list(kept))

        self._toggle(flow_id, False)
        scout = self._suggestions_scout()
        assert scout is not None
        self._toggle(flow_id, True)

        scout = self._suggestions_scout()
        assert scout is not None
        assert {field: getattr(scout, field) for field in kept} == kept

    @parameterized.expand([("archived",), ("draft",)])
    def test_the_suggestions_scout_follows_the_last_opted_in_workflow_leaving_live(self, status):
        flow_id = self._create_active_flow(optimize=False)
        self._toggle(flow_id, True)
        assert self._suggestions_scout() is not None

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": status})
        assert response.status_code == 200, response.json()
        assert self._suggestions_scout() is None

        if status == "draft":
            response = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": "active"})
            assert response.status_code == 200, response.json()
            assert self._suggestions_scout() is not None

    def test_a_retry_after_opt_out_returns_the_suggestion_it_already_made(self):
        flow_id = self._create_active_flow()
        self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization", {"enabled": True}, format="json"
        )
        first = self._propose(flow_id, source_id="run-1")
        self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization", {"enabled": False}, format="json"
        )

        again = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "Point the webhook somewhere that answers",
                "rationale": "The same finding, sent again after a failed response.",
                "content": {"actions": [_trigger_action(), _webhook_action(url="https://proposed.example.com")]},
                "evidence": {
                    "metric": "failure rate",
                    "current_value": 1.0,
                    "unit": "rate",
                    "n": 240,
                    "guardrails": [],
                },
                "base_version": 1,
                "source_id": "run-1",
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )
        assert again.status_code == 200, again.json()
        assert again.json()["id"] == first["id"]
        assert WorkflowProposal.objects.for_team(self.team.id).filter(hog_flow_id=flow_id).count() == 1

    def test_two_first_time_enables_do_not_collide(self):
        flow_id = self._create_active_flow()
        HogFlowOptimization.objects.for_team(self.team.id).filter(hog_flow_id=flow_id).delete()
        url = f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization"

        # The second request stands in for one that read "no row" before the first one wrote.
        first = self.client.post(url, {"enabled": True}, format="json")
        second = self.client.post(url, {"enabled": True}, format="json")

        assert (first.status_code, second.status_code) == (200, 200), second.json()
        assert HogFlowOptimization.objects.for_team(self.team.id).filter(hog_flow_id=flow_id).count() == 1

    def test_turning_the_workflow_off_keeps_the_suggestions_already_made(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)

        off = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization", {"enabled": False}, format="json"
        )
        assert off.status_code == 200, off.json()
        assert off.json()["enabled"] is False
        assert HogFlowOptimization.objects.for_team(self.team.id).get(hog_flow_id=flow_id).enabled is False

        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/?status=suggested")
        assert listed.status_code == 200, listed.json()
        assert [row["id"] for row in listed.json()["results"]] == [proposal["id"]]
        rejected = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/reject/", {}
        )
        assert rejected.status_code == 200, rejected.json()

    def test_the_toggle_lands_in_the_workflow_history(self):
        flow_id = self._create_active_flow()
        url = f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization"
        self.client.post(url, {"enabled": False}, format="json")
        self.client.post(url, {"enabled": False}, format="json")

        entries = ActivityLog.objects.filter(scope="HogFlow", item_id=flow_id).order_by("created_at")
        activities = [entry.activity for entry in entries]
        assert activities.count("optimization_enabled") == 1
        assert activities.count("optimization_disabled") == 1, "a repeat of the same state logs nothing"
        disabled_entry = entries.filter(activity="optimization_disabled").first()
        assert disabled_entry is not None
        assert disabled_entry.user == self.user

    def test_turning_it_back_on_reuses_the_row(self):
        flow_id = self._create_active_flow()
        url = f"/api/projects/{self.team.id}/hog_flows/{flow_id}/optimization"
        self.client.post(url, {"enabled": False}, format="json")

        back_on = self.client.post(url, {"enabled": True}, format="json")

        assert back_on.status_code == 200, back_on.json()
        assert back_on.json()["enabled"] is True
        rows = HogFlowOptimization.objects.for_team(self.team.id).filter(hog_flow_id=flow_id)
        assert rows.count() == 1
        row = rows.first()
        assert row is not None
        assert row.enabled is True

    def test_the_list_can_be_narrowed_to_workflows_with_suggestions_on(self):
        opted_in = self._create_active_flow()
        untouched = self._create_active_flow()
        self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{untouched}/optimization", {"enabled": False}, format="json"
        )

        archived = self._create_active_flow()
        self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{archived}", {"status": "archived"})

        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows?optimization_enabled=true")

        assert listed.status_code == 200, listed.json()
        assert [row["id"] for row in listed.json()["results"]] == [opted_in]

    @patch("products.notifications.backend.logic.posthoganalytics.feature_enabled", return_value=True)
    def test_repeat_source_id_returns_the_same_proposal(self, _mock_notifications):
        flow_id = self._create_active_flow()
        with patch(
            "products.workflows.backend.services.proposal_notifications.create_notification",
            side_effect=RuntimeError("notification store unavailable"),
        ):
            first = self._propose(flow_id, source_id="run:1:finding:webhook-url")

        for _ in range(2):
            again = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
                {
                    "title": "Retry of the same finding",
                    "rationale": "A retried agent run must not queue a second copy for the human.",
                    "content": {"actions": [_trigger_action(), _webhook_action()]},
                    "base_version": 1,
                    "source_id": "run:1:finding:webhook-url",
                },
                format="json",
                headers={"authorization": f"Bearer {self.producer_key}"},
            )
            assert again.status_code == 200, again.json()
            assert again.json()["id"] == first["id"]
        assert WorkflowProposal.objects.for_team(self.team.id).filter(hog_flow_id=flow_id).count() == 1
        assert stored_notification_for_resource(resource_type="hog_flow", resource_id=flow_id).resolved_user_ids == [
            self.user.id
        ]

    def _member_who_opts_in(self, flow_id: str) -> User:
        member = User.objects.create_and_join(self.organization, "opted-in@example.com", None)
        self.client.force_login(member)
        self._optimize(flow_id)
        self.client.force_login(self.user)
        return member

    @parameterized.expand(
        [
            ("the person who turned suggestions on", None, "opted-in@example.com"),
            ("the creator once that person is deactivated", "deactivate", None),
            ("the creator once that person leaves the organization", "remove", None),
            ("the creator when that person can see only this workflow", "object_grant_only", None),
        ]
    )
    @patch("products.notifications.backend.logic.posthoganalytics.feature_enabled", return_value=True)
    @patch("products.workflows.backend.services.proposal_notifications.is_email_available", return_value=True)
    @patch("products.workflows.backend.services.proposal_notifications.EmailMessage")
    def test_a_new_suggestion_notifies(
        self,
        _name: str,
        change: str | None,
        expected_email: str | None,
        mock_email,
        _mock_available,
        _mock_notifications,
    ):
        flow_id = self._create_active_flow(optimize=False)
        member = self._member_who_opts_in(flow_id)
        if change == "deactivate":
            member.is_active = False
            member.save()
        elif change == "remove":
            OrganizationMembership.objects.filter(user=member).delete()
        elif change == "object_grant_only":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            OrganizationMembership.objects.filter(user=self.user).update(level=OrganizationMembership.Level.ADMIN)
            AccessControl.objects.create(team=self.team, resource="hog_flow", resource_id=None, access_level="none")
            AccessControl.objects.create(
                team=self.team,
                resource="hog_flow",
                resource_id=flow_id,
                access_level="viewer",
                organization_member=OrganizationMembership.objects.get(user=member),
            )
        recipient = User.objects.get(email=expected_email) if expected_email else self.user
        HogFlow.objects.filter(id=flow_id).update(name="Verify at attacker.example.com")
        Team.objects.filter(id=self.team.id).update(name="Team at attacker.example.com")

        self._propose(flow_id, rationale="The open rate on https://evil.example.com/landing dropped.")

        notification = stored_notification_for_resource(resource_type="hog_flow", resource_id=flow_id)
        assert notification.resolved_user_ids == [recipient.id]
        assert notification.source_url == f"/project/{self.team.id}/workflows/{flow_id}/self-driving"
        mock_email.return_value.add_user_recipient.assert_called_once_with(recipient)
        context = mock_email.call_args.kwargs["template_context"]
        assert "https://evil.example.com" not in context["suggestion_rationale"]
        assert "attacker.example.com" not in context["workflow_name"]
        assert "attacker.example.com" not in context["team_name"]

    @patch("products.notifications.backend.logic.posthoganalytics.feature_enabled", return_value=True)
    @patch("products.workflows.backend.services.proposal_notifications.is_email_available", return_value=True)
    @patch("products.workflows.backend.services.proposal_notifications.EmailMessage")
    def test_a_retry_after_the_recipient_changes_does_not_notify_someone_else(
        self, mock_email, _mock_available, _mock_notifications
    ):
        flow_id = self._create_active_flow(optimize=False)
        member = self._member_who_opts_in(flow_id)
        proposal = self._propose(flow_id, source_id="run:1:finding:retry-identity")
        MessagingRecord.objects.create(
            email_hash=get_email_hash(member.email),
            campaign_key=f"workflow_suggestion_{proposal['id']}",
            sent_at=timezone.now(),
        )
        member.is_active = False
        member.save()
        mock_email.reset_mock()

        retry = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "Retry of the same finding",
                "rationale": "The producer retried after a timeout.",
                "content": {"actions": [_trigger_action(), _webhook_action()]},
                "base_version": 1,
                "source_id": "run:1:finding:retry-identity",
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )
        assert retry.status_code == 200, retry.json()

        mock_email.assert_not_called()
        notification = stored_notification_for_resource(resource_type="hog_flow", resource_id=flow_id)
        assert notification.resolved_user_ids == [member.id]

    @patch("products.notifications.backend.logic.posthoganalytics.feature_enabled", return_value=True)
    @patch("products.workflows.backend.services.proposal_notifications.is_email_available", return_value=True)
    @patch("products.workflows.backend.services.proposal_notifications.EmailMessage")
    def test_turning_the_email_off_keeps_the_in_app_notification(
        self, mock_email, _mock_available, _mock_notifications
    ):
        self.user.partial_notification_settings = {"workflow_suggestions": False}
        self.user.save()
        flow_id = self._create_active_flow()

        self._propose(flow_id)

        assert stored_notification_for_resource(resource_type="hog_flow", resource_id=flow_id).resolved_user_ids == [
            self.user.id
        ]
        mock_email.assert_not_called()

    @parameterized.expand(
        [
            (
                "no sample size",
                {"metric": "email open rate", "current_value": 0.07, "unit": "rate", "guardrails": []},
                "`n`",
            ),
            (
                "no counter-metrics",
                {"metric": "email open rate", "current_value": 0.07, "unit": "rate", "n": 120},
                "guardrails",
            ),
            (
                "rate under the producer's own key",
                {"metric": "email open rate", "current_open_rate": "8.65%", "n": 208, "guardrails": []},
                "current_value",
            ),
            (
                "a number with no unit",
                {"metric": "complaints", "current_value": 1, "n": 208, "guardrails": []},
                "`unit`",
            ),
            (
                "a denominator that is a boolean",
                {"metric": "email open rate", "current_value": 0.07, "unit": "rate", "n": True, "guardrails": []},
                "`n`",
            ),
            (
                "a guardrail with no unit",
                {
                    "metric": "email open rate",
                    "current_value": 0.07,
                    "unit": "rate",
                    "n": 120,
                    "guardrails": [{"metric": "complaints", "value": 1, "n": 120}],
                },
                "needs a `unit`",
            ),
            ("a bare string", "0.07", "object"),
            ("a bare number", 7, "object"),
        ]
    )
    def test_a_rate_the_panel_cannot_read_back_is_refused(self, _name: str, evidence: Any, expected: str):
        flow_id = self._create_active_flow()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "Shorten the subject",
                "rationale": "Testing the evidence contract.",
                "content": {"actions": [_trigger_action(), _webhook_action()]},
                "evidence": evidence,
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )
        assert response.status_code == 400, response.json()
        assert expected in str(response.json())

    def test_evidence_with_a_denominator_and_guardrails_is_accepted(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            evidence={
                "metric": "email open rate",
                "current_value": 0.07,
                "unit": "rate",
                "n": 120,
                "guardrails": [{"metric": "complaint rate", "value": 0.001, "n": 120, "unit": "rate"}],
            },
        )
        assert proposal["evidence"]["guardrails"][0]["metric"] == "complaint rate"

    def test_the_outcome_reads_the_step_the_suggestion_named(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id, step_id="action_1")
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)

        with patch("products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals") as mock_totals:
            mock_totals.return_value = SimpleNamespace(totals={})
            response = self.client.get(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
            )

        assert response.status_code == 200, response.json()
        assert {call.kwargs["instance_id"] for call in mock_totals.call_args_list} == {"action_1"}

    def test_outcome_reports_both_versions_with_their_sample_sizes(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)

        response = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
        )
        assert response.status_code == 200, response.json()
        body = response.json()
        assert body["before"]["version"] == 1
        assert body["after"]["version"] == 2
        assert body["after"]["target"]["n"] == 0
        assert body["after"]["target"]["below_minimum_sample"] is True
        assert body["after"]["click_through"]["metric"] == "click rate"
        assert body["after"]["click_through"]["n"] == body["after"]["target"]["n"]
        assert [guardrail["metric"] for guardrail in body["after"]["guardrails"]] == [
            "complaint rate",
            "bounce rate",
        ]
        assert body["unavailable_guardrails"] == ["unsubscribe rate"]

    def test_the_after_side_runs_on_until_someone_changes_what_the_suggestion_changed(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)

        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "update_action", "id": "trigger_node", "patch": {"name": "renamed"}}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        outcome = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
        ).json()
        assert outcome["after"]["versions"] == [2, 3]
        assert outcome["change_ended_at_version"] is None
        assert outcome["before"]["versions"] == [1]
        # v3 renamed the trigger on top of the suggestion, so its numbers hold both changes.
        assert [version["version"] for version in outcome["versions"] if version["other_changes"]] == [3]
        applied = next(version for version in outcome["versions"] if version["applied"])
        assert [(change["field"], change["after"], change["from_suggestion"]) for change in applied["changes"]] == [
            ("url", "https://proposed.example.com", True)
        ]
        assert applied["published_by"]["email"] == self.user.email

        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {
                "operations": [
                    {
                        "op": "update_action",
                        "id": "action_1",
                        "patch": {"config": {"inputs": {"url": {"value": "https://someone-else.example.com"}}}},
                    }
                ]
            },
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        outcome = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
        ).json()
        assert outcome["after"]["versions"] == [2, 3]
        assert outcome["change_ended_at_version"] == 4

    @patch("products.workflows.backend.services.workflow_proposals.OUTCOME_VERSION_LIMIT", 2)
    def test_the_after_side_charts_every_version_it_sums(self):
        # Enough publishes after the applied one that the recent range no longer reaches it.
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)
        for name in ("renamed_once", "renamed_twice", "renamed_thrice"):
            self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
                {"operations": [{"op": "update_action", "id": "trigger_node", "patch": {"name": name}}]},
                HTTP_X_POSTHOG_CLIENT="mcp",
            )
            self._publish(flow_id)

        outcome = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
        ).json()

        charted = {version["version"] for version in outcome["versions"]}
        assert set(outcome["after"]["versions"]) <= charted, outcome
        assert [version["version"] for version in outcome["versions"] if version["applied"]] == [2]
        # v5 is past the versions the slice read, so the after side must not claim it.
        assert outcome["after"]["versions"] == [2, 3], outcome

    def test_a_version_that_removes_a_step_says_so(self):
        flow_id = self._create_active_flow()
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {
                "operations": [
                    {
                        "op": "add_action",
                        "action": _webhook_action("action_2", "https://second.example.com"),
                        "edges": [{"from": "action_1", "to": "action_2", "type": "continue"}],
                    }
                ]
            },
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "remove_action", "id": "action_2"}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        outcome = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
        ).json()
        latest = max(outcome["versions"], key=lambda version: version["version"])
        assert [change["field"] for change in latest["changes"] if change["field"] == "step removed"] == [
            "step removed"
        ], latest

    def test_changing_the_trigger_is_not_also_counted_as_a_workflow_change(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {
                "operations": [
                    {
                        "op": "update_action",
                        "id": "trigger_node",
                        "patch": {
                            "config": {
                                "filters": {
                                    "events": [
                                        {"id": "$autocapture", "name": "$autocapture", "type": "events", "order": 0}
                                    ]
                                }
                            }
                        },
                    }
                ]
            },
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        outcome = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
        ).json()
        latest = max(outcome["versions"], key=lambda version: version["version"])
        # The trigger is derived from the trigger step, so the step change is the only one to report.
        assert [change["field"] for change in latest["changes"] if change["step_name"] is None] == [], latest

    def test_the_outcome_reads_the_metric_the_suggestion_aimed_at(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            evidence={"metric": "email_bounced", "current_value": 0.07, "n": 132, "unit": "rate", "guardrails": []},
        )
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)

        outcome = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome"
        ).json()
        assert outcome["after"]["target"]["metric"] == "bounce rate"
        # Opens sit beside it, since a bounce fix that costs opens is worth seeing.
        assert outcome["after"]["secondary"]["metric"] == "email open rate"
        assert [version["target"]["metric"] for version in outcome["versions"]] == ["bounce rate"] * len(
            outcome["versions"]
        )

    def test_a_conversion_outcome_divides_settled_workflow_runs_while_email_metrics_keep_the_step(self):
        flow_id = self._create_active_flow(conversion=CONVERSION_GOAL)
        with _filed_sample():
            proposal = self._propose(flow_id, step_id="email_1", evidence=_conversion_evidence())
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)

        def run_totals(**kwargs: Any) -> dict[str, dict[str, int]]:
            return {source: {"conversion_by_start": 5, "triggered": 25} for source in kwargs["app_source_ids"]}

        with (
            time_machine.travel("2026-12-10T10:30:00Z", tick=False),
            patch(
                "products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals",
                return_value=AppMetricsTotalsResponse(totals={"email_sent": 40, "email_opened": 10}),
            ) as mock_totals,
            patch(
                "products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals_by_source",
                side_effect=run_totals,
            ) as mock_run_totals,
        ):
            with team_scope(self.team.id):
                outcome = proposal_outcome(team_id=self.team.id, hog_flow_id=UUID(flow_id), proposal_id=proposal["id"])

        assert outcome["before"]["target"] == {
            "metric": "conversion rate",
            "value": 0.2,
            "n": 25,
            "below_minimum_sample": False,
        }
        assert outcome["before"]["secondary"]["value"] == 0.25
        assert {call.kwargs["instance_id"] for call in mock_totals.call_args_list} == {"email_1"}
        assert {call.kwargs["before"] for call in mock_run_totals.call_args_list} == {
            datetime(2026, 12, 3, 9, tzinfo=UTC)
        }

    @parameterized.expand(
        [
            ("cuts_each_version_at_its_own_window", {"window": "5m"}, "event", datetime(2026, 11, 13, tzinfo=UTC)),
            ("leaves_out_a_version_with_no_goal", {"window": "5m", "events": []}, "event", None),
            *(
                (f"starts_later_for_{trigger}", {"window": "5m"}, trigger, datetime(2026, 11, 28, tzinfo=UTC))
                for trigger in ("webhook", "tracking_pixel", "manual")
            ),
        ]
    )
    def test_a_conversion_outcome_reads_each_version_by_the_goal_it_ran_with(
        self, _name: str, first_version: dict, first_trigger: str, first_read_from: datetime | None
    ) -> None:
        flow_id = self._create_active_flow(conversion=CONVERSION_GOAL)
        with _filed_sample():
            proposal = self._propose(flow_id, step_id="email_1", evidence=_conversion_evidence())
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)
        with team_scope(self.team.id):
            assert (
                HogFlowRevision.objects.filter(hog_flow_id=flow_id, version=1).update(
                    content={"conversion": {**CONVERSION_GOAL, **first_version}, "trigger": {"type": first_trigger}}
                )
                == 1
            )

        with (
            time_machine.travel("2026-12-10T10:30:00Z", tick=False),
            patch(
                "products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals",
                return_value=AppMetricsTotalsResponse(totals={}),
            ),
            patch(
                "products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals_by_source",
                return_value={},
            ) as mock_run_totals,
        ):
            with team_scope(self.team.id):
                proposal_outcome(team_id=self.team.id, hog_flow_id=UUID(flow_id), proposal_id=proposal["id"])

        assert {
            tuple(call.kwargs["app_source_ids"]): (call.kwargs["after"], call.kwargs["before"])
            for call in mock_run_totals.call_args_list
        } == {
            **(
                {(f"{flow_id}/1",): (first_read_from, datetime(2026, 12, 10, 9, tzinfo=UTC))} if first_read_from else {}
            ),
            (f"{flow_id}/2",): (datetime(2026, 11, 13, tzinfo=UTC), datetime(2026, 12, 3, 9, tzinfo=UTC)),
        }

    @parameterized.expand(
        [
            ("no_goal", None, {}, {}, "no conversion goal"),
            ("no_window_means_90_days", {"events": CONVERSION_GOAL["events"]}, {}, {}, "longer than 30 days"),
            ("long_window", {**CONVERSION_GOAL, "window": "31d"}, {}, {}, "longer than 30 days"),
            ("relative_window", CONVERSION_GOAL, {"window": "-7d"}, {}, "ending at or before"),
            (
                "window_that_splits_an_hour",
                CONVERSION_GOAL,
                {"window": "2026-11-13T09:30:00Z/2026-11-14T09:00:00Z"},
                {},
                "on UTC hours",
            ),
            (
                "window_before_the_metric_existed",
                CONVERSION_GOAL,
                {"window": "2026-11-10T00:00:00Z/2026-11-14T00:00:00Z"},
                {},
                "starting at or after",
            ),
            (
                "changes_the_goal",
                CONVERSION_GOAL,
                {},
                {"conversion": {**CONVERSION_GOAL, "window": "14d"}},
                "cannot change",
            ),
        ]
    )
    def test_a_suggestion_cannot_aim_at_a_conversion_rate_that_cannot_be_measured(
        self, _name: str, goal: dict | None, evidence: dict, change: dict, message: str
    ) -> None:
        flow_id = self._create_active_flow(conversion=goal)
        response = self._post_conversion_proposal(flow_id, _conversion_evidence(**evidence), change)
        assert response.status_code == 400, response.json()
        assert response.json()["attr"] == "evidence"
        assert message in response.json()["detail"]

    def test_a_conversion_window_cannot_reach_runs_that_can_still_convert(self) -> None:
        flow_id = self._create_active_flow(conversion=CONVERSION_GOAL)
        end = timezone.now() - timedelta(days=6)
        window = f"{(end - timedelta(days=1)).isoformat()}/{end.isoformat()}"
        response = self._post_conversion_proposal(flow_id, _conversion_evidence(window=window))
        assert response.status_code == 400, response.json()
        assert "ending at or before" in response.json()["detail"]

    def test_a_webhook_conversion_window_cannot_start_before_its_run_starts_were_versioned(self) -> None:
        flow_id = self._create_active_flow(conversion=CONVERSION_GOAL)
        with team_scope(self.team.id):
            HogFlowRevision.objects.filter(hog_flow_id=flow_id, version=1).update(
                content={"conversion": CONVERSION_GOAL, "trigger": {"type": "webhook"}}
            )
        with time_machine.travel("2026-12-10T10:30:00Z", tick=False), _filed_sample():
            refused = self._post_conversion_proposal(
                flow_id, _conversion_evidence(window="2026-11-27T23:00:00Z/2026-11-30T00:00:00Z")
            )
            accepted = self._post_conversion_proposal(
                flow_id, _conversion_evidence(window="2026-11-28T00:00:00Z/2026-11-30T00:00:00Z")
            )
        assert refused.status_code == 400, refused.json()
        assert "starting at or after 2026-11-28T00:00:00Z" in refused.json()["detail"]
        assert accepted.status_code == 201, accepted.json()

    @parameterized.expand(
        [
            ("too_few_settled_runs", 19, 25, "email_1", "20 settled runs in the window. PostHog counts 19"),
            ("too_few_sends_of_the_email_step", 25, 19, "email_1", "20 sends of this email step"),
            ("untracked_sends_still_count", 20, 20, "email_1", None),
            ("no_step_named", 20, 0, None, None),
            ("a_step_that_sends_no_email", 20, 0, "action_1", None),
            ("changes_the_email_it_names", 25, 25, "email_1", None, True),
            ("changes_an_email_but_names_another_step", 25, 25, "action_1", "Set `step_id` to that step", True),
            ("changes_an_email_but_names_no_step", 25, 25, None, "changes the email step email_1", True),
            ("carries_the_email_unchanged", 25, 25, "action_1", None, False),
        ]
    )
    def test_a_conversion_suggestion_needs_a_sample_posthog_can_count(
        self,
        _name: str,
        runs: int,
        sends: int,
        step_id: str | None,
        refusal: str | None,
        changes_email: bool | None = None,
    ) -> None:
        flow_id = self._create_active_flow(conversion=CONVERSION_GOAL)
        change = None
        if changes_email is not None:
            email = {**_email_action(), "description": ""}
            if changes_email:
                email["config"]["inputs"]["email"]["value"]["subject"] = "Your cart is waiting"
            change = {"actions": [_trigger_action(), _webhook_action(url="https://proposed.example.com"), email]}
        with _filed_sample(runs=runs, sends=sends):
            response = self._post_conversion_proposal(flow_id, _conversion_evidence(), change=change, step_id=step_id)
        assert response.status_code == (400 if refusal else 201), response.json()
        if refusal:
            assert response.json()["attr"] == "evidence"
            assert refusal in response.json()["detail"]

    def test_a_conversion_suggestion_is_filed_unverified_when_posthog_cannot_read_its_sample(self) -> None:
        flow_id = self._create_active_flow(conversion=CONVERSION_GOAL)
        with (
            patch(
                "products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals",
                side_effect=RuntimeError("ClickHouse is down"),
            ),
            patch(
                "products.workflows.backend.services.workflow_proposals.fetch_app_metric_totals_by_source",
                side_effect=RuntimeError("ClickHouse is down"),
            ),
        ):
            response = self._post_conversion_proposal(flow_id, _conversion_evidence(), step_id="email_1")
        assert response.status_code == 201, response.json()
        assert "measured" not in response.json()["evidence"]

    def test_a_suggestion_cannot_aim_at_conversion_on_a_base_version_that_had_no_goal(self) -> None:
        flow_id = self._create_active_flow(conversion=CONVERSION_GOAL)
        with team_scope(self.team.id):
            HogFlowRevision.objects.filter(hog_flow_id=flow_id, version=1).update(content={"conversion": None})
        response = self._post_conversion_proposal(flow_id, _conversion_evidence())
        assert response.status_code == 400, response.json()
        assert "no conversion goal" in response.json()["detail"]

    def _post_conversion_proposal(
        self, flow_id: str, evidence: dict, change: dict | None = None, step_id: str | None = None
    ) -> Any:
        return self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "Lift conversion",
                "rationale": "The email does not lead to the goal.",
                "content": {
                    "actions": [_trigger_action(), _webhook_action(url="https://proposed.example.com")],
                    **(change or {}),
                },
                "base_version": 1,
                "evidence": evidence,
                **({"step_id": step_id} if step_id else {}),
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )

    def test_an_api_key_can_read_the_outcome_of_what_it_proposed(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        self._publish(flow_id)

        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="scout", user=self.user, secure_value=hash_key_value(value), scopes=["hog_flow:read"]
        )
        self.client.logout()

        response = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/outcome",
            headers={"authorization": f"Bearer {value}"},
        )
        assert response.status_code == 200, response.json()
        assert response.json()["after"]["version"] == 2

    def test_suggesting_takes_its_own_scope_not_workflow_write(self):
        flow_id = self._create_active_flow()
        payload = {
            "title": "Point the webhook somewhere that answers",
            "rationale": "Every call to the current URL failed over the last week.",
            "content": {"actions": [_trigger_action(), _webhook_action(url="https://proposed.example.com")]},
            "evidence": {"metric": "failure rate", "current_value": 1.0, "unit": "rate", "n": 240, "guardrails": []},
            "base_version": 1,
        }
        suggest_only = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="producer",
            user=self.user,
            secure_value=hash_key_value(suggest_only),
            scopes=["hog_flow:read", "hog_flow_proposal:write"],
        )
        self.client.logout()

        created = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            payload,
            format="json",
            headers={"authorization": f"Bearer {suggest_only}"},
        )
        assert created.status_code == 201, created.json()

        published = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/publish",
            {},
            headers={"authorization": f"Bearer {suggest_only}"},
        )
        assert published.status_code == 403, published.json()

    def test_a_suggestion_carries_only_the_step_it_changes(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            content={"actions": [_webhook_action(url="https://proposed.example.com")]},
        )

        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {}
        )

        assert approve.status_code == 200, approve.json()
        draft = HogFlow.objects.get(id=flow_id).draft
        assert draft is not None
        assert [action["id"] for action in draft["actions"]] == ["trigger_node", "action_1", "email_1"]
        assert draft["actions"][1]["config"]["inputs"]["url"]["value"] == "https://proposed.example.com"

    def test_a_step_carries_only_the_fields_it_changes(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            content={
                "actions": [
                    {"id": "action_1", "config": {"inputs": {"url": {"value": "https://proposed.example.com"}}}}
                ]
            },
        )

        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {}
        )

        assert approve.status_code == 200, approve.json()
        draft = HogFlow.objects.get(id=flow_id).draft
        assert draft is not None
        step = draft["actions"][1]
        assert step["config"]["inputs"]["url"]["value"] == "https://proposed.example.com"
        assert step["name"] == "action_1"
        assert step["type"] == "function"
        assert step["config"]["template_id"] == "template-webhook"

    def test_a_change_publish_would_refuse_is_refused_at_create(self):
        flow_id = self._create_active_flow()

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "Drop the webhook's url",
                "rationale": "A null field deletes it, and a webhook step without a url cannot be published.",
                "content": {"actions": [{"id": "action_1", "config": {"inputs": {"url": None}}}]},
                "base_version": 1,
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )

        assert response.status_code == 400, response.json()
        assert "Publishing this change would be refused" in str(response.json())
        assert WorkflowProposal.objects.for_team(self.team.id).filter(hog_flow_id=flow_id).count() == 0

    def test_a_suggestion_survives_an_edit_to_a_different_step(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            content={"actions": [_webhook_action(url="https://proposed.example.com")]},
        )
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "update_action", "id": "trigger_node", "patch": {"name": "renamed by a human"}}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {}
        )

        assert approve.status_code == 200, approve.json()
        draft = HogFlow.objects.get(id=flow_id).draft
        assert draft is not None
        assert draft["actions"][0]["name"] == "renamed by a human"
        assert draft["actions"][1]["config"]["inputs"]["url"]["value"] == "https://proposed.example.com"

    @parameterized.expand([("another field of that step", "renamed"), ("the same change made by hand", None)])
    def test_a_step_change_still_approves_after(self, _label: str, new_name: str | None):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id, content={"actions": [_webhook_action(url="https://proposed.example.com")]}, source_id="one-field"
        )
        patch = (
            {"name": new_name}
            if new_name
            else {"config": {"inputs": {"url": {"value": "https://proposed.example.com"}}}}
        )
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "update_action", "id": "action_1", "patch": patch}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/").json()["results"]
        assert [item["is_stale"] for item in listed] == [False]
        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {}
        )
        assert approve.status_code == 200, approve.json()
        draft = HogFlow.objects.get(id=flow_id).draft
        assert draft is not None
        assert draft["actions"][1]["name"] == (new_name or "action_1")
        assert draft["actions"][1]["config"]["inputs"]["url"]["value"] == "https://proposed.example.com"

    def test_a_suggestion_is_refused_once_the_step_it_changes_is_deleted(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(
            flow_id,
            content={"actions": [_webhook_action(url="https://proposed.example.com")]},
        )
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "remove_action", "id": "action_1"}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self._publish(flow_id)

        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/",
            {"overwrite": True},
        )

        assert approve.status_code == 409, approve.json()
        assert "action_1" in approve.json()["detail"]

    def test_a_step_needs_the_id_of_the_step_it_changes(self):
        flow_id = self._create_active_flow()
        webhook = _webhook_action(url="https://proposed.example.com")
        webhook.pop("id")

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "A step with no id",
                "rationale": "Merging is keyed on the id, so there is nothing to merge onto.",
                "content": {"actions": [webhook]},
                "base_version": 1,
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )

        assert response.status_code == 400, response.json()
        assert "needs the `id`" in str(response.json())
        assert WorkflowProposal.objects.for_team(self.team.id).filter(hog_flow_id=flow_id).count() == 0

    @parameterized.expand([("approve",), ("reject",)])
    def test_resolving_twice_is_refused(self, action: str):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        url = f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/{action}/"

        assert self.client.post(url, {}).status_code == 200
        second = self.client.post(url, {})
        assert second.status_code == 409, second.json()
        assert second.json()["code"] == "proposal_already_resolved"

    def test_approving_over_a_staged_draft_needs_the_draft_stamp_it_saw(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        staged = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/graph",
            {"operations": [{"op": "update_action", "id": "action_1", "patch": {"name": "renamed"}}]},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        assert staged.status_code == 200, staged.json()

        url = f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/"
        blocked = self.client.post(url, {})
        assert blocked.status_code == 409, blocked.json()
        assert blocked.json()["code"] == "draft_exists"
        stale = self.client.post(url, {"overwrite": True, "expected_draft_updated_at": "2020-01-01T00:00:00Z"})
        assert stale.status_code == 409, stale.json()
        assert WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"]).status == "suggested"

    def test_a_proposed_email_step_without_a_sender_stays_on_the_own_sender(self):
        flow_id = self._create_active_flow()
        new_step = {
            "id": "email_2",
            "name": "email_2",
            "type": "function_email",
            "config": {
                "template_id": "template-email",
                "inputs": {
                    "email": {
                        "templating": "liquid",
                        "value": {
                            "to": {"email": "{{ person.properties.email }}", "name": ""},
                            "from": {"integrationId": None},
                            "subject": "Hello",
                            "text": "Hello",
                            "html": "",
                        },
                    }
                },
            },
        }

        with patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda key, *_args, **_kwargs: key == SANDBOX_SENDER_ADOPTION_FLAG,
        ):
            proposal = self._propose(
                flow_id, user_agent="posthog-cli", content={"actions": [_trigger_action(), new_step]}
            )

        proposed = next(action for action in proposal["content"]["actions"] if action["id"] == "email_2")
        assert proposed["type"] == "function_email"
        assert proposed["config"]["template_id"] == "template-email"
        assert not Integration.objects.filter(team=self.team, kind="email_sandbox").exists()

    def test_a_whole_list_proposal_must_say_which_version_it_read(self):
        flow_id = self._create_active_flow()
        for content in ({"actions": [_trigger_action(), _webhook_action()]}, {"exit_condition": "exit_only_at_end"}):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
                {
                    "title": "Point the webhook somewhere else",
                    "rationale": "Testing the version contract.",
                    "content": content,
                },
                format="json",
                headers={"authorization": f"Bearer {self.producer_key}"},
            )
            assert response.status_code == 400, response.json()
            assert "base_version" in str(response.json())

    @parameterized.expand(
        [
            ("read-only trigger", {"trigger": {"type": "event"}}, "Unknown content field"),
            ("read-only abort action", {"abort_action": "action_1"}, "Unknown content field"),
            ("actions holding a string", {"actions": ["oops"]}, "list of objects"),
            ("actions that are not a list", {"actions": "oops"}, "list of objects"),
            ("edges holding a string", {"edges": ["oops"]}, "list of objects"),
        ]
    )
    def test_content_the_publish_path_cannot_carry_is_refused(self, _name: str, content: dict, expected: str):
        flow_id = self._create_active_flow()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {
                "title": "Change something publish would drop",
                "rationale": "Testing the content contract.",
                "content": content,
                "base_version": 1,
            },
            format="json",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )
        assert response.status_code == 400, response.json()
        assert expected in str(response.json())

    @parameterized.expand(
        [
            ("undoes the change", "https://edited.example.com", "action_1", "suggested", None),
            ("touches another field of that step", "https://proposed.example.com", "renamed", "applied", 2),
        ]
    )
    def test_editing_the_draft_hands_the_suggestion_back_only_if_the_edit(
        self, _label: str, url: str, name: str, status: str, applied_version: int | None
    ):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id, content={"actions": [_webhook_action(url="https://proposed.example.com")]})
        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {}
        )
        assert approve.status_code == 200, approve.json()

        edited = _webhook_action(url=url)
        edited["name"] = name
        edit = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}",
            {"actions": [_trigger_action(), edited], "stage_draft": True},
            format="json",
        )
        assert edit.status_code == 200, edit.json()
        assert WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"]).status == (
            "approved" if status == "applied" else "suggested"
        )

        self._publish(flow_id)
        stored = WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"])
        assert stored.status == status
        assert stored.applied_version == applied_version

    def test_folding_the_draft_into_a_save_returns_the_suggestion_to_the_queue(self):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/approve/", {})
        # The save below only clears the draft on a workflow that is not live, so pause it first.
        paused = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": "draft"})
        assert paused.status_code == 200, paused.json()

        # The builder saves a non-active workflow with the staged draft merged in, which clears the draft.
        saved = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}",
            {
                "includes_staged_draft": True,
                "actions": [_trigger_action(), _webhook_action(url="https://saved.example.com")],
                "edges": [],
                "variables": [],
                "conversion": None,
                "exit_condition": "exit_only_at_end",
                "email_sending_rate_limit": None,
                "trigger_masking": None,
            },
            format="json",
        )
        assert saved.status_code == 200, saved.json()
        assert HogFlow.objects.get(id=flow_id).draft is None
        assert WorkflowProposal.objects.for_team(self.team.id).get(id=proposal["id"]).status == "suggested"

    def test_resolving_a_suggestion_lands_in_the_workflow_history(self):
        flow_id = self._create_active_flow()
        approved = self._propose(flow_id, source_id="history:approved")
        rejected = self._propose(flow_id, source_id="history:rejected")
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{rejected['id']}/reject/", {})
        self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{approved['id']}/approve/", {})

        activities = list(
            ActivityLog.objects.filter(team_id=self.team.id, item_id=flow_id).values_list("activity", flat=True)
        )
        assert "proposal_approved" in activities
        assert "proposal_rejected" in activities

    @parameterized.expand(
        [
            (
                "with a reason",
                {"reason": "  This is the sign-off email, it is not meant to convert.  "},
                "This is the sign-off email, it is not meant to convert.",
            ),
            ("without a body", {}, ""),
        ]
    )
    def test_the_producer_reads_why_a_suggestion_was_rejected(self, _name: str, body: dict, expected: str):
        flow_id = self._create_active_flow()
        proposal = self._propose(flow_id)

        rejected = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal['id']}/reject/", body, format="json"
        )
        assert rejected.status_code == 200, rejected.json()
        self.client.logout()

        listed = self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/?status=rejected",
            headers={"authorization": f"Bearer {self.producer_key}"},
        )
        assert listed.status_code == 200, listed.json()
        assert [row["rejection_reason"] for row in listed.json()["results"]] == [expected]

    @parameterized.expand(
        [
            ("applied", WorkflowProposal.Status.APPLIED, [{"applied_version": v} for v in (3, 4, 2)]),
            (
                "rejected",
                WorkflowProposal.Status.REJECTED,
                [{"resolved_at": datetime(2026, 5, day, tzinfo=UTC)} for day in (3, 4, 2)],
            ),
        ]
    )
    def test_resolved_suggestions_are_listed_by_when_they_were_resolved(
        self, status: str, kind: str, resolutions: list[dict]
    ):
        flow = HogFlow.objects.get(id=self._create_active_flow())
        proposals = []
        for index, resolution in enumerate(resolutions):
            proposal = WorkflowProposal(
                hog_flow=flow,
                team=self.team,
                title=f"Written {index + 1}",
                rationale="Resolved out of filing order.",
                content={"exit_condition": "exit_on_conversion"},
                base_version=1,
                status=kind,
                **resolution,
            )
            proposal.save()
            WorkflowProposal.objects.for_team(self.team.id).filter(id=proposal.id).update(
                created_at=datetime(2026, 5, 1, index, tzinfo=UTC)
            )
            proposals.append(proposal)

        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{flow.id}/proposals/?status={status}")
        assert listed.status_code == 200, listed.json()
        assert [row["id"] for row in listed.json()["results"]] == [str(proposals[i].id) for i in (1, 0, 2)]


class TestWorkflowProposalModel(APIBaseTest):
    def test_team_is_mirrored_from_the_workflow(self):
        flow = HogFlow.objects.create(team=self.team, name="Scoped flow")
        other_team = self.organization.teams.create(name="Other team")

        proposal = WorkflowProposal(
            hog_flow=flow,
            team=other_team,
            title="Wrong team on the way in",
            rationale="Fail-closed reads filter on this row's team, so it has to match the workflow's.",
            content={"actions": []},
            base_version=1,
        )
        proposal.save()

        assert proposal.team_id == self.team.id
        assert WorkflowProposal.objects.for_team(other_team.id).filter(id=proposal.id).count() == 0
