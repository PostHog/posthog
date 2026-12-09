import re
import json
from collections.abc import Callable
from copy import deepcopy
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext

import responses
from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from posthog.models import User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.temporal.oauth import resolve_scopes

from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.workflows.backend.facade.api import get_workflow_owner_id
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_optimization import HogFlowOptimization

_ENFORCED = "products.workflows.backend.presentation.views.hog_flow.task_owner_enforced"
_IN_FLIGHT = "products.workflows.backend.presentation.views.hog_flow.get_hog_flow_in_flight_count"

_TRIGGER = {
    "id": "trigger_node",
    "name": "trigger_1",
    "type": "trigger",
    "config": {
        "type": "event",
        "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
    },
}
_SCHEDULE_TRIGGER = {"id": "trigger_node", "name": "trigger_1", "type": "trigger", "config": {"type": "schedule"}}
_EXIT = {"id": "exit_node", "name": "exit", "type": "exit", "config": {"reason": "done"}}
_EDGES = [
    {"from": "trigger_node", "to": "action_1", "type": "continue"},
    {"from": "action_1", "to": "exit_node", "type": "continue"},
]
_VARIABLES = [{"key": "topic", "type": "string", "label": "Topic", "default": "billing"}]
_EVENT = {"event": "$pageview", "distinct_id": "d", "properties": {}}
_READS = resolve_scopes("read_only", include_internal_scopes=False)
_FIRST_FULL_ONLY_SCOPE = next(
    scope
    for scope in resolve_scopes("full", include_internal_scopes=False)
    if scope not in {"hog_flow:write", "task:write", *_READS}
)
_NO_TASK_STEP = "This workflow has no Create AI task step."


def _task_template() -> dict:
    template = deepcopy(MOCK_NODE_TEMPLATES[0])
    template["id"] = "template-posthog-create-task"
    template["name"] = "Create AI task"
    template["inputs_schema"] = [
        {"key": "prompt", "type": "string", "label": "Instructions", "secret": False, "required": True},
        {
            "key": "posthog_mcp_scopes",
            "type": "choice",
            "label": "PostHog access",
            "secret": False,
            "required": False,
            "default": "read_only",
            "choices": [{"label": "Read only", "value": "read_only"}, {"label": "Full access", "value": "full"}],
        },
    ]
    return template


def _task_step(prompt: str = "Summarize {variables.topic}", access: str = "read_only") -> dict:
    return {
        "id": "action_1",
        "name": "action_1",
        "type": "function",
        "config": {
            "template_id": "template-posthog-create-task",
            "inputs": {"prompt": {"value": prompt}, "posthog_mcp_scopes": {"value": access}},
        },
    }


def _webhook_step(url: str = "https://example.com") -> dict:
    return {
        "id": "action_1",
        "name": "action_1",
        "type": "function",
        "config": {"template_id": "template-webhook", "inputs": {"url": {"value": url}}},
    }


_TASK_ACTIONS = [_TRIGGER, _task_step(), _EXIT]
_CHANGED_TASK_ACTIONS = [_TRIGGER, _task_step(prompt="Delete every dashboard"), _EXIT]
_WEBHOOK_ACTIONS = [_TRIGGER, _webhook_step(), _EXIT]
_OTHER_TRIGGER = {
    **_TRIGGER,
    "config": {
        "type": "event",
        "filters": {"events": [{"id": "$identify", "name": "$identify", "type": "events", "order": 0}]},
    },
}


class TestHogFlowTaskOwnership(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_template_to_db(_task_template())
        sync_template_to_db(MOCK_NODE_TEMPLATES[0])
        self.owner = self.user
        self.teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "pw")
        self.enforced = True
        enforced = patch(_ENFORCED, side_effect=lambda *args: self.enforced)
        enforced.start()
        self.addCleanup(enforced.stop)

    def _url(self, flow_id: str, suffix: str = "") -> str:
        return f"/api/projects/{self.team.id}/hog_flows/{flow_id}{suffix}"

    def _create_flow(self, actions: list[dict], **fields: Any) -> str:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Task flow", "actions": actions, "edges": _EDGES, "variables": _VARIABLES, **fields},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()["id"]

    def _key_client(self, user: User, scopes: list[str]) -> APIClient:
        self.user = user
        key = self.create_personal_api_key_with_scopes(scopes)
        self.user = self.owner
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
        return client

    def _client_for(self, user: User) -> APIClient:
        client = APIClient()
        client.force_login(user)
        return client

    def _take(self, client: APIClient, flow_id: str, **overrides: Any) -> Any:
        flow = HogFlow.objects.get(pk=flow_id)
        body = {
            "base_updated_at": flow.updated_at.isoformat(),
            "base_draft_updated_at": flow.draft_updated_at.isoformat() if flow.draft_updated_at else None,
            **overrides,
        }
        return client.post(self._url(flow_id, "/take_task_ownership"), body, format="json")

    def _stage(self, flow_id: str, actions: list[dict]) -> None:
        staged = self.client.patch(self._url(flow_id), {"actions": actions, "stage_draft": True}, format="json")
        assert staged.status_code == status.HTTP_200_OK, staged.json()

    def _publish(self, client: APIClient, flow_id: str) -> Any:
        with patch(_IN_FLIGHT, side_effect=Exception("down")):
            preview = client.post(self._url(flow_id, "/publish"), {})
        assert preview.status_code == status.HTTP_200_OK, preview.json()
        return client.post(
            self._url(flow_id, "/publish"), {"confirm": True, "confirm_token": preview.json()["confirm_token"]}
        )

    def _owner_id(self, flow_id: str) -> int | None:
        return HogFlow.objects.get(pk=flow_id).task_run_as_user_id

    def _assert_refused(self, response: Any, code: str = "task_owner_required") -> None:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == code, response.json()

    def test_the_first_task_step_runs_as_whoever_adds_it(self) -> None:
        created_with_task = self._create_flow(_TASK_ACTIONS)
        created_without = self._create_flow(_WEBHOOK_ACTIONS)

        added = self._client_for(self.teammate).patch(
            self._url(created_without), {"actions": _TASK_ACTIONS}, format="json"
        )

        assert added.status_code == status.HTTP_200_OK, added.json()
        assert added.json()["task_run_as_user"]["id"] == self.teammate.id
        assert self._owner_id(created_with_task) == self.owner.id

    def test_any_editor_can_remove_every_task_step_which_clears_the_owner(self) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)

        removed = self._client_for(self.teammate).patch(
            self._url(flow_id), {"actions": _WEBHOOK_ACTIONS}, format="json"
        )

        assert removed.status_code == status.HTTP_200_OK, removed.json()
        assert removed.json()["task_run_as_user"] is None
        assert self._owner_id(flow_id) is None
        assert get_workflow_owner_id(team_id=self.team.id, workflow_id=UUID(flow_id)) == self.owner.id

    @parameterized.expand(
        [
            ("status_only", {"status": "active"}),
            ("metadata_only", {"name": "Renamed", "description": "New words"}),
            ("tags_only", {"tags": ["ops"]}),
        ]
    )
    def test_a_teammate_may_make_changes_that_leave_what_runs_alone(self, _name: str, body: dict) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)

        response = self._client_for(self.teammate).patch(self._url(flow_id), body, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._owner_id(flow_id) == self.owner.id

    def _teammate_updates_live(self, flow_id: str) -> Any:
        return self._client_for(self.teammate).patch(
            self._url(flow_id), {"actions": _CHANGED_TASK_ACTIONS}, format="json"
        )

    def _activate(self, flow_id: str) -> None:
        activated = self.client.patch(self._url(flow_id), {"status": "active"}, format="json")
        assert activated.status_code == status.HTTP_200_OK, activated.json()

    def _activate_and_stage(self, flow_id: str) -> None:
        self._activate(flow_id)
        self._stage(flow_id, _CHANGED_TASK_ACTIONS)

    def _owner_changes_the_prompt(self, flow_id: str) -> None:
        changed = self.client.patch(self._url(flow_id), {"actions": _CHANGED_TASK_ACTIONS}, format="json")
        assert changed.status_code == status.HTTP_200_OK, changed.json()

    def _proposal_is_filed(self, flow_id: str) -> None:
        self._activate(flow_id)
        HogFlowOptimization.objects.for_team(self.team.id).create(hog_flow_id=flow_id, enabled=True)
        filed = self._key_client(self.owner, ["hog_flow:read", "hog_flow_proposal:write"]).post(
            self._url(flow_id, "/proposals/"),
            {
                "title": "Sharpen the prompt",
                "rationale": "Summaries are too long.",
                "content": {"actions": _CHANGED_TASK_ACTIONS},
                "base_version": HogFlow.objects.get(pk=flow_id).version,
            },
            format="json",
        )
        assert filed.status_code == status.HTTP_201_CREATED, filed.json()
        self.proposal_id = filed.json()["id"]

    @parameterized.expand(
        [
            ("update_live", None, lambda test, flow_id, teammate: test._teammate_updates_live(flow_id)),
            *(
                (
                    name,
                    None,
                    lambda test, flow_id, teammate, body=body: teammate.patch(test._url(flow_id), body, format="json"),
                )
                for name, body in (
                    ("trigger_filter", {"actions": [_OTHER_TRIGGER, _task_step(), _EXIT]}),
                    ("variable_default", {"variables": [{**_VARIABLES[0], "default": "exports"}]}),
                    ("edges", {"edges": [{"from": "trigger_node", "to": "exit_node", "type": "continue"}]}),
                )
            ),
            (
                "graph",
                None,
                lambda test, flow_id, teammate: teammate.patch(
                    test._url(flow_id, "/graph"),
                    {
                        "operations": [
                            {
                                "op": "update_action",
                                "id": "action_1",
                                "patch": {"config": _CHANGED_TASK_ACTIONS[1]["config"]},
                            }
                        ]
                    },
                    format="json",
                ),
            ),
            (
                "stage_draft",
                _activate,
                lambda test, flow_id, teammate: teammate.patch(
                    test._url(flow_id), {"actions": _CHANGED_TASK_ACTIONS, "stage_draft": True}, format="json"
                ),
            ),
            (
                "restore_revision",
                _owner_changes_the_prompt,
                lambda test, flow_id, teammate: teammate.post(test._url(flow_id, "/revisions/1/restore"), {}),
            ),
            ("publish", _activate_and_stage, lambda test, flow_id, teammate: test._publish(teammate, flow_id)),
            (
                "discard_draft",
                _activate_and_stage,
                lambda test, flow_id, teammate: teammate.post(test._url(flow_id, "/discard_draft"), {}),
            ),
            (
                "approve_proposal",
                _proposal_is_filed,
                lambda test, flow_id, teammate: teammate.post(
                    test._url(flow_id, f"/proposals/{test.proposal_id}/approve/"), {}
                ),
            ),
        ]
    )
    def test_only_the_owner_may_change_what_a_task_workflow_runs(
        self,
        _name: str,
        prepare: Callable[["TestHogFlowTaskOwnership", str], None] | None,
        change: Callable[["TestHogFlowTaskOwnership", str, APIClient], Any],
    ) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)
        if prepare is not None:
            prepare(self, flow_id)
        before = HogFlow.objects.get(pk=flow_id)

        response = change(self, flow_id, self._client_for(self.teammate))

        self._assert_refused(response)
        after = HogFlow.objects.get(pk=flow_id)
        assert (after.actions, after.edges, after.variables, after.draft, after.task_run_as_user_id) == (
            before.actions,
            before.edges,
            before.variables,
            before.draft,
            before.task_run_as_user_id,
        )

    def test_shadow_mode_logs_the_refusal_and_lets_the_change_through(self) -> None:
        self.enforced = False
        flow_id = self._create_flow(_TASK_ACTIONS)

        with capture_logs() as logs:
            response = self._teammate_updates_live(flow_id)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert HogFlow.objects.get(pk=flow_id).actions[1]["config"]["inputs"]["prompt"]["value"] == (
            "Delete every dashboard"
        )
        assert self._owner_id(flow_id) == self.owner.id
        assert [
            {key: log[key] for key in ("team_id", "hog_flow_id", "surface", "code", "missing_scope")}
            for log in logs
            if log["event"] == "workflow_task_owner_gate_shadow_denied"
        ] == [
            {
                "team_id": self.team.id,
                "hog_flow_id": flow_id,
                "surface": "partial_update",
                "code": "task_owner_required",
                "missing_scope": None,
            }
        ]

    @parameterized.expand(
        [
            ("without_task_write", "read_only", ["hog_flow:write", *_READS], "task:write"),
            ("read_only_key_on_a_full_access_step", "full", ["hog_flow:write", "task:write", *_READS], None),
        ]
    )
    def test_the_owners_key_needs_the_task_steps_scopes(
        self, _name: str, access: str, scopes: list[str], missing: str | None
    ) -> None:
        flow_id = self._create_flow([_TRIGGER, _task_step(access=access), _EXIT])

        response = self._key_client(self.owner, scopes).patch(
            self._url(flow_id), {"actions": [_TRIGGER, _task_step("New words", access), _EXIT]}, format="json"
        )

        self._assert_refused(response, "task_scope_required")
        assert f"needs a key with the {missing or _FIRST_FULL_ONLY_SCOPE} scope" in response.json()["detail"]

    def test_taking_ownership_runs_the_task_steps_as_the_caller_and_locks_out_the_creator(self) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)
        teammate = self._client_for(self.teammate)

        taken = self._take(teammate, flow_id)

        assert taken.status_code == status.HTTP_200_OK, taken.json()
        assert taken.json()["task_run_as_user"]["id"] == self.teammate.id
        assert get_workflow_owner_id(team_id=self.team.id, workflow_id=UUID(flow_id)) == self.teammate.id
        logged = ActivityLog.objects.filter(item_id=flow_id, activity="task_ownership_taken").get()
        assert [
            (change["field"], change["before"]["email"], change["after"]["email"])
            for change in (logged.detail or {})["changes"]
            if change["field"] == "task_run_as_user"
        ] == [("task_run_as_user", self.owner.email, self.teammate.email)]
        assert self._teammate_updates_live(flow_id).status_code == status.HTTP_200_OK
        self._assert_refused(self.client.patch(self._url(flow_id), {"actions": _TASK_ACTIONS}, format="json"))

    def test_taking_ownership_twice_changes_nothing_the_second_time(self) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)
        teammate = self._client_for(self.teammate)
        assert self._take(teammate, flow_id).status_code == status.HTTP_200_OK
        updated_at = HogFlow.objects.get(pk=flow_id).updated_at

        again = self._take(teammate, flow_id)

        assert again.status_code == status.HTTP_200_OK, again.json()
        assert HogFlow.objects.get(pk=flow_id).updated_at == updated_at

    @parameterized.expand(
        [
            ("live_changed", {"base_updated_at": "2020-01-01T00:00:00Z"}),
            ("draft_changed", {"base_draft_updated_at": "2020-01-01T00:00:00Z"}),
            ("draft_omitted", {"base_draft_updated_at": None}),
        ]
    )
    def test_taking_ownership_of_a_workflow_that_changed_since_review_is_refused(
        self, _name: str, overrides: dict
    ) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)
        self._activate(flow_id)
        self._stage(flow_id, _CHANGED_TASK_ACTIONS)

        response = self._take(self._client_for(self.teammate), flow_id, **overrides)

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert self._owner_id(flow_id) == self.owner.id

    def test_taking_ownership_of_a_workflow_without_task_steps_is_refused(self) -> None:
        flow_id = self._create_flow(_WEBHOOK_ACTIONS)

        response = self._take(self._client_for(self.teammate), flow_id)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == _NO_TASK_STEP

    @parameterized.expand(
        [
            ("without_task_write", "read_only", None, ["hog_flow:write", *_READS], "task:write"),
            ("full_access_live_step", "full", None, ["hog_flow:write", "task:write", *_READS], _FIRST_FULL_ONLY_SCOPE),
            (
                "full_access_staged_step",
                "read_only",
                "full",
                ["hog_flow:write", "task:write", *_READS],
                _FIRST_FULL_ONLY_SCOPE,
            ),
        ]
    )
    def test_taking_ownership_needs_the_task_scopes_even_in_shadow_mode(
        self, _name: str, live_access: str, staged_access: str | None, scopes: list[str], missing: str
    ) -> None:
        self.enforced = False
        flow_id = self._create_flow([_TRIGGER, _task_step(access=live_access), _EXIT])
        if staged_access is not None:
            self._activate(flow_id)
            self._stage(flow_id, [_TRIGGER, _task_step(access=staged_access), _EXIT])

        response = self._take(self._key_client(self.teammate, scopes), flow_id)

        self._assert_refused(response, "task_scope_required")
        assert f"needs a key with the {missing} scope" in response.json()["detail"]
        assert self._owner_id(flow_id) == self.owner.id

    def test_an_owner_whose_user_was_deleted_reads_as_no_one(self) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)
        HogFlow.objects.filter(pk=flow_id).update(task_run_as_user_id=self.teammate.id)
        self.teammate.delete()

        single = self.client.get(self._url(flow_id))
        listed = self.client.get(f"/api/projects/{self.team.id}/hog_flows")

        assert single.status_code == status.HTTP_200_OK, single.json()
        assert single.json()["task_run_as_user"] is None
        assert [flow["task_run_as_user"] for flow in listed.json()["results"]] == [None]

    def test_listing_reads_owners_without_a_query_per_workflow(self) -> None:
        def list_queries() -> int:
            with CaptureQueriesContext(connection) as queries:
                assert self.client.get(f"/api/projects/{self.team.id}/hog_flows").status_code == status.HTTP_200_OK
            return len(queries)

        self._create_flow(_TASK_ACTIONS)
        one = list_queries()
        for email in ("a@posthog.com", "b@posthog.com"):
            flow_id = self._create_flow(_TASK_ACTIONS)
            other = User.objects.create_and_join(self.organization, email, "pw")
            HogFlow.objects.filter(pk=flow_id).update(task_run_as_user_id=other.id)

        assert list_queries() == one

    def _test_step(
        self, client: APIClient, flow_id: str, *, mocked: bool, step: str = "action_1", body: dict | None = None
    ) -> tuple[Any, list[dict]]:
        sent: list[dict] = []

        def worker(request: Any) -> tuple[int, dict, str]:
            sent.append(json.loads(request.body))
            return 200, {}, json.dumps({"status": "success", "errors": [], "logs": [], "request_origins": []})

        with responses.RequestsMock(assert_all_requests_are_fired=False) as cdp:
            cdp.add_callback(
                responses.POST,
                re.compile(
                    rf"{re.escape(settings.CDP_API_URL)}/api/projects/{self.team.id}/hog_flows/[^/]+/invocations"
                ),
                callback=worker,
            )
            response = client.post(
                self._url(flow_id, "/invocations/"),
                {
                    "globals": {"event": _EVENT},
                    "mock_async_functions": mocked,
                    "current_action_id": step,
                    **(body or {}),
                },
                format="json",
            )
        return response, sent

    @parameterized.expand([("mocked", True, "action_1"), ("live_non_task_step", False, "exit_node")])
    def test_a_teammate_may_preview_a_task_workflow(self, _name: str, mocked: bool, step: str) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)

        response, sent = self._test_step(self._client_for(self.teammate), flow_id, mocked=mocked, step=step)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [
            (request["current_action_id"], request["mock_async_functions"], request["globals"]["event"]["properties"])
            for request in sent
        ] == [(step, mocked, {})]

    @parameterized.expand(
        [
            ("without_task_write", ["hog_flow:write", *_READS], None, "task:write"),
            (
                "raising_the_step_to_full_access",
                ["hog_flow:write", "task:write", *_READS],
                {"configuration": {"actions": [_TRIGGER, _task_step(access="full"), _EXIT]}},
                _FIRST_FULL_ONLY_SCOPE,
            ),
        ]
    )
    def test_a_live_task_step_test_needs_the_steps_scopes(
        self, _name: str, scopes: list[str], body: dict | None, missing: str
    ) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)

        response, sent = self._test_step(self._key_client(self.owner, scopes), flow_id, mocked=False, body=body)

        self._assert_refused(response, "task_scope_required")
        assert f"needs a key with the {missing} scope" in response.json()["detail"]
        assert sent == []

    def test_a_teammate_may_not_run_a_live_task_step(self) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)

        response, sent = self._test_step(self._client_for(self.teammate), flow_id, mocked=False)

        self._assert_refused(response)
        assert sent == []

    def test_a_live_task_step_test_runs_the_authorized_snapshot(self) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)

        response, sent = self._test_step(self.client, flow_id, mocked=False)

        assert response.status_code == status.HTTP_200_OK, response.json()
        stored = HogFlow.objects.get(pk=flow_id)
        assert [request["configuration"]["actions"] for request in sent] == [stored.actions]

    def test_anyone_may_live_test_a_task_step_in_an_unsaved_workflow(self) -> None:
        unsaved_id = "0193f1d2-5b7e-7c4a-9e21-3f6b8d2a4c10"

        response, sent = self._test_step(
            self.client,
            unsaved_id,
            mocked=False,
            body={"configuration": {"actions": _TASK_ACTIONS, "edges": _EDGES, "variables": _VARIABLES}},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert len(sent) == 1

    def _create_scheduled_flow(self) -> str:
        flow_id = self._create_flow([_SCHEDULE_TRIGGER, _task_step(), _EXIT])
        activated = self.client.patch(self._url(flow_id), {"status": "active"}, format="json")
        assert activated.status_code == status.HTTP_200_OK, activated.json()
        return flow_id

    def _run(self, client: APIClient, flow_id: str, variables: dict) -> tuple[Any, list[dict]]:
        with responses.RequestsMock(assert_all_requests_are_fired=False) as cdp:
            cdp.add(
                responses.POST,
                f"{settings.CDP_API_URL}/api/projects/{self.team.id}/hog_flows/{flow_id}/scheduled_invocations",
                json={"status": "queued", "invocation_id": "abc-123"},
            )
            response = client.post(self._url(flow_id, "/run/"), {"variables": variables}, format="json")
            sent = [json.loads(call.request.body) for call in cdp.calls]
        return response, sent

    @parameterized.expand(
        [
            ("owner_with_variables", "owner", {"topic": "exports"}, True),
            ("teammate_without_variables", "teammate", {}, True),
            ("teammate_with_variables", "teammate", {"topic": "exports"}, False),
        ]
    )
    def test_only_the_owner_may_start_a_task_run_with_variables(
        self, _name: str, who: str, variables: dict, allowed: bool
    ) -> None:
        flow_id = self._create_scheduled_flow()

        response, sent = self._run(self._client_for(getattr(self, who)), flow_id, variables)

        if allowed:
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert [request["variables"] for request in sent] == [{"topic": variables.get("topic", "billing")}]
        else:
            self._assert_refused(response)
            assert sent == []

    def test_shadow_mode_lets_a_teammate_start_a_task_run_with_variables(self) -> None:
        self.enforced = False
        flow_id = self._create_scheduled_flow()

        with capture_logs() as logs:
            response, sent = self._run(self._client_for(self.teammate), flow_id, {"topic": "exports"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert len(sent) == 1
        assert [log["surface"] for log in logs if log["event"] == "workflow_task_owner_gate_shadow_denied"] == ["run"]

    def test_a_teammate_may_schedule_a_task_run_only_without_variables(self) -> None:
        flow_id = self._create_scheduled_flow()
        teammate = self._client_for(self.teammate)
        schedule = {"rrule": "FREQ=WEEKLY;INTERVAL=1;BYDAY=MO", "starts_at": "2026-08-03T09:00:00Z"}

        plain = teammate.post(self._url(flow_id, "/schedules"), schedule, format="json")
        with_variables = teammate.post(
            self._url(flow_id, "/schedules"), {**schedule, "variables": {"topic": "exports"}}, format="json"
        )
        changed = teammate.patch(
            self._url(flow_id, f"/schedules/{plain.json()['id']}"), {"variables": {"topic": "exports"}}, format="json"
        )

        assert plain.status_code == status.HTTP_201_CREATED, plain.json()
        self._assert_refused(with_variables)
        self._assert_refused(changed)

    def test_a_teammate_may_not_rerun_a_task_workflows_invocations(self) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)

        with patch(
            "products.workflows.backend.presentation.views.hog_flow.rerun_hog_invocations",
            return_value=MagicMock(status_code=200, json=lambda: {"rerun_job_id": "job", "queued_count": 0}),
        ):
            response = self._client_for(self.teammate).post(
                self._url(flow_id, "/rerun"),
                {"filter": {"window_start": "2026-01-01T00:00:00Z", "window_end": "2026-01-02T00:00:00Z"}},
                format="json",
            )

        self._assert_refused(response)

    def test_a_teammate_may_still_file_a_proposal_for_a_task_workflow(self) -> None:
        flow_id = self._create_flow(_TASK_ACTIONS)
        self._activate(flow_id)
        HogFlowOptimization.objects.for_team(self.team.id).create(hog_flow_id=flow_id, enabled=True)

        response = self._key_client(self.teammate, ["hog_flow:read", "hog_flow_proposal:write"]).post(
            self._url(flow_id, "/proposals/"),
            {
                "title": "Sharpen the prompt",
                "rationale": "Summaries are too long.",
                "content": {"actions": _CHANGED_TASK_ACTIONS},
                "base_version": HogFlow.objects.get(pk=flow_id).version,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
