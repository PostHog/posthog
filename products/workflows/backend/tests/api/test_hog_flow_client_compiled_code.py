import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.test import override_settings

from parameterized import parameterized

from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.workflows.backend.facade.ab_tests import AB_TESTS_FLAG
from products.workflows.backend.facade.sandbox_email import SANDBOX_SENDER_ADOPTION_FLAG
from products.workflows.backend.models.hog_flow.hog_flow import (
    SANDBOX_EMAIL_ACTION_TYPE,
    SUPPORTED_ACTION_TYPES,
    HogFlow,
)
from products.workflows.backend.models.hog_flow_optimization import HogFlowOptimization
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.presentation.views.hog_flow import WORKFLOWS_CONDITION_FILTER_GROUPS_FLAG
from products.workflows.backend.services.workflow_classification import TRIGGER_TYPES
from products.workflows.backend.tests.api.test_hog_flow import _SECRET_TEMPLATE_ID, _secret_input_template

MARKER = "client-compiled-marker"
# A user value may hold a key that shares a compiled key's name; only the compiled keys around it are dropped.
USER_VALUE = {"bytecode": "user-header-value"}


def _compiled() -> dict[str, Any]:
    return {
        "bytecode": ["_H", 1, 32, MARKER],
        "bytecode_sig": MARKER,
        "bytecode_error": MARKER,
        "bytecode_contract": MARKER,
        "transpiled": {"lang": "ts", "code": MARKER, "stl": []},
        "input_deps": [MARKER],
    }


def _filters(valid: bool, client_code: bool = True) -> dict[str, Any]:
    nested = _compiled() if client_code else {}
    filters = {
        "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0, **nested}],
        "properties": [{"key": "$browser", "value": "Chrome", "operator": "exact", "type": "event", **nested}],
        **nested,
    }
    if not valid:
        filters["source"] = "not-a-valid-source"
    return filters


def _condition(valid: bool) -> dict[str, Any]:
    properties: Any = [{"key": "plan", "value": "paid", "operator": "exact", "type": "person"}]
    return {"filters": {"properties": properties if valid else "not-a-list", **_compiled()}}


def _inputs(valid: bool) -> dict[str, Any]:
    return {
        "url": {"value": "https://example.com/{event.event}" if valid else 123, **_compiled()},
        "body": {"value": {"uuid": "{event.uuid}"}, **_compiled()},
        "headers": {"value": USER_VALUE, **_compiled()},
    }


def _step(step_type: str, config: dict[str, Any]) -> dict[str, Any]:
    return {"id": f"{step_type}_node", "name": step_type, "type": step_type, "config": config}


def _flow(trigger: dict[str, Any], *steps: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"name": "Client compiled code", "actions": [_step("trigger", trigger), *steps], **fields}


def _event_trigger(valid: bool = True, client_code: bool = False) -> dict[str, Any]:
    return {"type": "event", "filters": _filters(valid, client_code)}


def _function_trigger(trigger_type: str) -> Callable[[bool], dict[str, Any]]:
    return lambda valid: _flow(
        {"type": trigger_type, "template_id": "template-webhook", "inputs": _inputs(valid), "filters": _compiled()}
    )


def _audience_trigger(trigger_type: str) -> Callable[[bool], dict[str, Any]]:
    return lambda valid: _flow(
        {"type": trigger_type, "filters": {"properties": [] if valid else "not-a-list", **_compiled()}}
    )


def _warehouse_trigger(trigger_type: str) -> Callable[[bool], dict[str, Any]]:
    return lambda valid: _flow(
        {
            "type": trigger_type,
            "table_name": "example_table",
            "filters": {"properties": [] if valid else "not-a-list", **_compiled()},
        }
    )


def _fixed_template_step(step_type: str, input_key: str) -> Callable[[bool], dict[str, Any]]:
    return lambda valid: _flow(
        _event_trigger(), _step(step_type, {"inputs": {input_key: {"value": "hello", **_compiled()}}})
    )


TRIGGERS: dict[str, Callable[[bool], dict[str, Any]]] = {
    "event": lambda valid: _flow(_event_trigger(valid, client_code=True)),
    "data-warehouse-table": _warehouse_trigger("data-warehouse-table"),
    "data-warehouse-view": _warehouse_trigger("data-warehouse-view"),
    # Every save checks an internal-event trigger strictly, so both cases send a valid one.
    "internal-event": lambda valid: _flow(
        {"type": "internal-event", "filters": {"events": [{"id": "$conversation_message_sent"}], **_compiled()}}
    ),
    "batch": _audience_trigger("batch"),
    "schedule": _audience_trigger("schedule"),
    "cohort": _audience_trigger("cohort"),
    "api": _audience_trigger("api"),
    "webhook": _function_trigger("webhook"),
    "manual": _function_trigger("manual"),
    "tracking_pixel": _function_trigger("tracking_pixel"),
}

STEPS: dict[str, Callable[[bool], dict[str, Any]]] = {
    "trigger": TRIGGERS["event"],
    "function": lambda valid: _flow(
        _event_trigger(),
        _step("function", {"template_id": "template-webhook", "inputs": _inputs(valid), **_compiled()}),
    ),
    "function_email": _fixed_template_step("function_email", "email"),
    "function_sms": _fixed_template_step("function_sms", "message"),
    "function_push": _fixed_template_step("function_push", "title"),
    "delay": lambda valid: _flow(
        _event_trigger(),
        _step("delay", {"delay_until": {"expression": "now()" if valid else "", **_compiled()}}),
    ),
    "wait_until_condition": lambda valid: _flow(
        _event_trigger(),
        _step(
            "wait_until_condition",
            {
                "condition": _condition(valid),
                "events": [{"filters": _filters(valid)}],
                "max_wait_duration": "1h",
            },
        ),
    ),
    "wait_until_time_window": lambda valid: _flow(
        _event_trigger(), _step("wait_until_time_window", {"day": "any", "time": "any", "filters": _compiled()})
    ),
    "conditional_branch": lambda valid: _flow(
        _event_trigger(), _step("conditional_branch", {"conditions": [_condition(valid)]})
    ),
    "random_cohort_branch": lambda valid: _flow(
        _event_trigger(), _step("random_cohort_branch", {"cohorts": [{"percentage": 100}], "filters": _compiled()})
    ),
    "exit": lambda valid: _flow(_event_trigger(), _step("exit", {"reason": "done", "filters": _compiled()})),
    # A goal that fails its checks is refused even on a draft, so only the valid shape can be stored.
    "ab_test": lambda valid: _flow(
        _event_trigger(),
        _step(
            "ab_test",
            {
                "arms": [{"key": "control", "weight": 50}, {"key": "challenger", "weight": 50}],
                "metric": "conversion",
                "goal": {
                    "window": "1d",
                    "filters": [{"key": "plan", "value": "paid", "operator": "exact", "type": "person", **_compiled()}],
                    "events": [{"filters": _filters(True)}],
                    **_compiled(),
                },
            },
        ),
    ),
    SANDBOX_EMAIL_ACTION_TYPE: lambda valid: _flow(
        _event_trigger(),
        _step(
            SANDBOX_EMAIL_ACTION_TYPE,
            {"inputs": {"email": {"value": {"to": {"email": "person@example.com"}, "subject": "Hi"}, **_compiled()}}},
        ),
    ),
}

FLOW_FIELDS: dict[str, Callable[[bool], dict[str, Any]]] = {
    "conversion": lambda valid: _flow(
        _event_trigger(),
        conversion={
            "window": "1d",
            "filters": [{"key": "plan", "value": "paid", "operator": "exact", "type": "person", **_compiled()}],
            "events": [{"filters": _filters(valid)}],
            **_compiled(),
        },
    ),
    "trigger_masking": lambda valid: _flow(
        _event_trigger(), trigger_masking={"ttl": 60, "hash": "{person.id}", **_compiled()}
    ),
}

# The older A/B goal shape: one filters object instead of a list, which the save moves into the goal's events.
STEP_SHAPES: dict[str, Callable[[bool], dict[str, Any]]] = {
    "conditional_branch_property_group": lambda valid: _flow(
        _event_trigger(),
        _step(
            "conditional_branch",
            {
                "conditions": [
                    {
                        "filters": {
                            "properties": {
                                "type": "AND",
                                "values": [
                                    {
                                        "type": "AND",
                                        "values": [
                                            {
                                                "key": "plan",
                                                "type": "person",
                                                "operator": "exact",
                                                "value": "paid",
                                                **_compiled(),
                                            }
                                        ],
                                    }
                                ],
                            },
                            **_compiled(),
                        }
                    }
                ]
            },
        ),
    ),
    "function_mappings": lambda valid: _flow(
        _event_trigger(),
        _step(
            "function",
            {
                "template_id": "template-webhook",
                "inputs": _inputs(valid),
                "mappings": [{"inputs": _inputs(valid), "filters": _filters(True)}],
            },
        ),
    ),
    # Every save checks a step's own filters strictly, so both cases send valid ones.
    "step_filters": lambda valid: _flow(
        _event_trigger(),
        {
            **_step(
                "function",
                {"template_id": "template-webhook", "inputs": {"url": {"value": "https://example.com"}}},
            ),
            "filters": _filters(True),
        },
    ),
    "ab_test_goal_filters_object": lambda valid: _flow(
        _event_trigger(),
        _step(
            "ab_test",
            {
                "arms": [{"key": "control", "weight": 50}, {"key": "challenger", "weight": 50}],
                "metric": "conversion",
                "goal": {"window": "1d", "filters": _filters(True)},
            },
        ),
    ),
}

PATHS = {
    **{f"trigger_{name}": build for name, build in TRIGGERS.items()},
    **{f"step_{name}": build for name, build in {**STEPS, **STEP_SHAPES}.items()},
    **FLOW_FIELDS,
}


def _assert_no_client_code(value: Any) -> None:
    dumped = json.dumps(value, default=str)
    assert MARKER not in dumped, dumped


@override_settings(WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED=True)
class TestHogFlowClientCompiledCode(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_template_to_db(MOCK_NODE_TEMPLATES[0])
        flags = patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda key, *_args, **_kwargs: (
                key in (SANDBOX_SENDER_ADOPTION_FLAG, AB_TESTS_FLAG, WORKFLOWS_CONDITION_FILTER_GROUPS_FLAG)
            ),
        )
        flags.start()
        self.addCleanup(flags.stop)

    def _stored(self, flow_id: str) -> dict[str, Any]:
        flow = HogFlow.objects.get(pk=flow_id)
        return {
            "actions": flow.actions,
            "trigger": flow.trigger,
            "conversion": flow.conversion,
            "trigger_masking": flow.trigger_masking,
            "draft": flow.draft,
        }

    def _sent_to_cdp(self, flow_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with patch("products.workflows.backend.presentation.views.hog_flow.create_hog_flow_invocation_test") as invoke:
            invoke.return_value = MagicMock(status_code=200, json=lambda: {"status": "success"})
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}/invocations",
                {"globals": {"event": {"event": "$pageview", "properties": {}}}, **body},
            )
        assert response.status_code == 200, response.json()
        return invoke.call_args.kwargs["payload"]

    @parameterized.expand(
        [
            (f"{name}_{mode}", name, mode == "valid")
            for name in PATHS
            for mode in ("invalid", "valid")
            # Some paths have no invalid shape, so their builder ignores the flag.
            if mode == "valid" or PATHS[name](False) != PATHS[name](True)
        ]
    )
    def test_a_web_draft_and_its_test_runs_keep_no_client_compiled_code(self, _name: str, path: str, valid: bool):
        payload = PATHS[path](valid)
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", payload)
        assert response.status_code == 201, response.json()
        flow_id = response.json()["id"]
        _assert_no_client_code(self._stored(flow_id))

        _assert_no_client_code(self._sent_to_cdp(flow_id, {"configuration": PATHS[path](valid)}))
        _assert_no_client_code(self._sent_to_cdp(str(uuid4()), {"configuration": PATHS[path](valid)}))

    @parameterized.expand(
        [
            ("trigger_event",),
            ("step_function",),
            ("step_delay",),
            ("step_wait_until_condition",),
            ("step_conditional_branch",),
            ("conversion",),
            ("trigger_masking",),
        ]
    )
    def test_an_api_save_keeps_no_client_compiled_code(self, path: str):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows", PATHS[path](True), HTTP_X_POSTHOG_CLIENT="mcp"
        )
        assert response.status_code == 201, response.json()
        _assert_no_client_code(self._stored(response.json()["id"]))

    def test_a_staged_draft_test_run_sends_no_client_compiled_code(self):
        live = _flow(
            _event_trigger(),
            _step("function", {"template_id": "template-webhook", "inputs": {"url": {"value": "https://example.com"}}}),
        )
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", {**live, "status": "active"})
        assert response.status_code == 201, response.json()
        flow_id = response.json()["id"]

        staged = PATHS["step_function"](False)
        staged["conversion"] = FLOW_FIELDS["conversion"](False)["conversion"]
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {**staged, "stage_draft": True}
        )
        assert response.status_code == 200, response.json()
        assert HogFlow.objects.get(pk=flow_id).draft is not None
        _assert_no_client_code(self._stored(flow_id))

        _assert_no_client_code(self._sent_to_cdp(flow_id, {"use_draft": True}))

    @parameterized.expand([("step_function",), ("step_filters",), *[(field,) for field in FLOW_FIELDS]])
    def test_an_approved_proposal_stages_no_client_compiled_code(self, path: str):
        live = _flow(
            _event_trigger(),
            _step("function", {"template_id": "template-webhook", "inputs": {"url": {"value": "https://example.com"}}}),
        )
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", {**live, "status": "active"})
        assert response.status_code == 201, response.json()
        flow_id, version = response.json()["id"], response.json()["version"]
        HogFlowOptimization.objects.for_team(self.team.id).create(hog_flow_id=flow_id, enabled=True)
        producer_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="producer",
            user=self.user,
            secure_value=hash_key_value(producer_key),
            scopes=["hog_flow:read", "hog_flow_proposal:write"],
        )
        if path in FLOW_FIELDS:
            content = {path: FLOW_FIELDS[path](False)[path]}
        elif path == "step_filters":
            content = {"actions": [{"id": "function_node", "filters": _filters(True)}]}
        else:
            content = {"actions": [{"id": "function_node", "config": {"inputs": _inputs(True)}}]}

        proposal = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/",
            {"title": "Change it", "rationale": "Better.", "content": content, "base_version": version},
            headers={"authorization": f"Bearer {producer_key}"},
        )
        assert proposal.status_code == 201, proposal.json()
        approve = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/proposals/{proposal.json()['id']}/approve/", {}
        )
        assert approve.status_code == 200, approve.json()

        _assert_no_client_code(self._stored(flow_id))
        _assert_no_client_code(self._sent_to_cdp(flow_id, {"use_draft": True}))

    def _planted_content(self) -> dict[str, Any]:
        # Content stored as a client sent it, compiled code included.
        return {
            "actions": [
                _step("trigger", _event_trigger(client_code=True)),
                {
                    **_step(
                        "function",
                        {
                            "template_id": "template-webhook",
                            "inputs": {"url": {"value": "https://example.com/{event.event}", **_compiled()}},
                        },
                    ),
                    "filters": _filters(True),
                },
            ],
            "edges": [{"from": "trigger_node", "to": "function_node", "type": "continue"}],
            "conversion": FLOW_FIELDS["conversion"](True)["conversion"],
            "trigger_masking": {"ttl": 60, "hash": "{person.id}", **_compiled()},
        }

    def _active_flow(self) -> str:
        live = _flow(
            _event_trigger(),
            _step("function", {"template_id": "template-webhook", "inputs": {"url": {"value": "https://example.com"}}}),
        )
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", {**live, "status": "active"})
        assert response.status_code == 201, response.json()
        return response.json()["id"]

    @parameterized.expand(
        [("valid", True, False), ("refused_by_validation", False, False), ("inputs_as_a_list", True, True)]
    )
    def test_a_stored_workflow_with_client_compiled_code_is_tested_with_server_code_only(
        self, _name: str, has_trigger: bool, inputs_as_list: bool
    ):
        flow_id = self._active_flow()
        planted = self._planted_content()
        actions = planted["actions"] if has_trigger else planted["actions"][1:]
        if inputs_as_list:
            function_config = actions[-1]["config"]
            function_config["inputs"] = list(function_config["inputs"].values())
        HogFlow.objects.filter(pk=flow_id).update(
            actions=actions, edges=planted["edges"], trigger=_event_trigger(client_code=True)
        )

        sent = self._sent_to_cdp(flow_id, {})

        _assert_no_client_code(sent)
        if has_trigger and not inputs_as_list:
            url_input = sent["configuration"]["actions"][1]["config"]["inputs"]["url"]
            assert url_input["bytecode"][0] == "_H", url_input

    def test_a_draft_stored_with_client_compiled_code_is_tested_with_server_code_only(self):
        flow_id = self._active_flow()
        HogFlow.objects.filter(pk=flow_id).update(draft={**self._planted_content(), "abort_action": "function_node"})

        sent = self._sent_to_cdp(flow_id, {"use_draft": True})

        _assert_no_client_code(sent)
        url_input = sent["configuration"]["actions"][1]["config"]["inputs"]["url"]
        assert url_input["bytecode"][0] == "_H", url_input
        assert sent["configuration"]["abort_action"] == "function_node"

    def test_a_restored_revision_with_client_compiled_code_is_tested_with_server_code_only(self):
        flow_id = self._active_flow()
        revision = (
            HogFlowRevision.objects.for_team(self.team.id).filter(hog_flow_id=flow_id).order_by("version").first()
        )
        assert revision is not None
        HogFlowRevision.objects.unscoped().filter(pk=revision.pk).update(
            content={**revision.content, **self._planted_content()}
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/{flow_id}/revisions/{revision.version}/restore", {}
        )
        assert response.status_code == 200, response.json()

        _assert_no_client_code(self._sent_to_cdp(flow_id, {"use_draft": True}))

    def test_inputs_that_are_not_keyed_by_name_are_refused(self):
        payload = _flow(
            _event_trigger(),
            _step("function", {"template_id": "template-webhook", "inputs": list(_inputs(True).values())}),
        )
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", payload)
        assert response.status_code == 400, response.json()

        with patch("products.workflows.backend.presentation.views.hog_flow.create_hog_flow_invocation_test") as invoke:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/new/invocations",
                {"globals": {"event": {"event": "$pageview", "properties": {}}}, "configuration": payload},
            )
        assert response.status_code == 400, response.json()
        invoke.assert_not_called()

    def test_a_draft_step_compiles_the_inputs_that_pass_and_keeps_the_rest_as_typed(self):
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", PATHS["step_function"](False))
        assert response.status_code == 201, response.json()

        inputs = HogFlow.objects.get(pk=response.json()["id"]).actions[1]["config"]["inputs"]
        assert inputs["url"] == {"value": 123}
        assert inputs["headers"]["value"] == USER_VALUE
        assert inputs["body"]["bytecode"]["uuid"][0] == "_H"
        _assert_no_client_code(inputs)

    def test_a_draft_step_drops_client_compiled_code_from_a_recovered_secret(self):
        sync_template_to_db(_secret_input_template())
        step = _step("function", {"template_id": _SECRET_TEMPLATE_ID, "inputs": {"url": {"value": 123}}})
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", _flow(_event_trigger(), step))
        assert response.status_code == 201, response.json()
        flow_id = response.json()["id"]
        flow = HogFlow.objects.get(pk=flow_id)
        flow.encrypted_inputs = {"function_node": {"api_key": {"value": 123, **_compiled()}}}
        flow.save(update_fields=["encrypted_inputs"])

        step["config"]["inputs"]["api_key"] = {"secret": True}
        response = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", _flow(_event_trigger(), step))
        assert response.status_code == 200, response.json()

        stored = HogFlow.objects.get(pk=flow_id)
        _assert_no_client_code([stored.actions, stored.encrypted_inputs])
        assert stored.encrypted_inputs["function_node"]["api_key"] == {"value": 123}

    def test_every_trigger_and_step_type_has_client_compiled_code_coverage(self):
        assert set(TRIGGERS) == TRIGGER_TYPES
        assert set(STEPS) == set(SUPPORTED_ACTION_TYPES)
