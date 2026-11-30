from typing import Any

from posthog.test.base import BaseTest

from django.test import SimpleTestCase

from parameterized import parameterized

from products.workflows.backend.facade.enums import WorkflowKind
from products.workflows.backend.facade.workflow_classification import lifecycle_event_properties
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.services.workflow_classification import kind_q


def _steps(*types: Any) -> list[dict[str, Any]]:
    return [{"id": f"step_{index}", "type": step_type, "config": {}} for index, step_type in enumerate(types)]


CASES: list[tuple[str, str | None, Any, WorkflowKind, list[str]]] = [
    ("email", None, _steps("trigger", "function_email", "exit"), WorkflowKind.MESSAGING, ["email"]),
    ("sandbox_email", None, _steps("trigger", "email_sandbox"), WorkflowKind.MESSAGING, ["email"]),
    ("sms", None, _steps("trigger", "function_sms"), WorkflowKind.MESSAGING, ["sms"]),
    ("push", None, _steps("trigger", "function_push"), WorkflowKind.MESSAGING, ["push"]),
    (
        "mixed_channels_with_slack",
        None,
        _steps("trigger", "function_push", "function", "function_email", "function_email"),
        WorkflowKind.MESSAGING,
        ["email", "push"],
    ),
    ("slack_only", None, _steps("trigger", "function", "delay"), WorkflowKind.AUTOMATION, []),
    ("unknown_origin_with_email", "spreadsheets", _steps("function_email"), WorkflowKind.MESSAGING, ["email"]),
    ("unknown_origin_without_message", "spreadsheets", _steps("function"), WorkflowKind.AUTOMATION, []),
    ("loop_with_email", "loops", _steps("function_email"), WorkflowKind.LOOP, ["email"]),
    ("broadcast", "broadcasts", _steps("trigger", "function_email"), WorkflowKind.BROADCAST, ["email"]),
    (
        "transactional_email_template",
        "transactional_emails",
        _steps("function_email"),
        WorkflowKind.TRANSACTIONAL_EMAIL,
        ["email"],
    ),
    (
        "transactional_code_email",
        "transactional_email_keys",
        _steps("function_email"),
        WorkflowKind.TRANSACTIONAL_EMAIL,
        ["email"],
    ),
    ("transactional_push", "transactional_push", _steps("function_push"), WorkflowKind.TRANSACTIONAL_PUSH, ["push"]),
    ("owned_origin_without_steps", "broadcasts", [], WorkflowKind.BROADCAST, []),
    ("no_steps", None, [], WorkflowKind.AUTOMATION, []),
    ("actions_saved_as_an_object", None, {"type": "function_email"}, WorkflowKind.AUTOMATION, []),
    ("step_without_a_type", None, [{"id": "a", "config": {}}], WorkflowKind.AUTOMATION, []),
    ("non_object_steps", None, ["function_email", 7, None], WorkflowKind.AUTOMATION, []),
    ("non_string_step_type", None, [{"id": "a", "type": 7}], WorkflowKind.AUTOMATION, []),
    ("step_type_as_a_list", None, [{"id": "a", "type": ["function_email"]}], WorkflowKind.AUTOMATION, []),
]

KIND_SETS: list[frozenset[WorkflowKind]] = [
    *(frozenset({kind}) for kind in WorkflowKind),
    frozenset({WorkflowKind.MESSAGING, WorkflowKind.AUTOMATION}),
    frozenset({WorkflowKind.MESSAGING, WorkflowKind.AUTOMATION, WorkflowKind.LOOP}),
    frozenset({WorkflowKind.BROADCAST, WorkflowKind.MESSAGING}),
]


class TestWorkflowClassification(BaseTest):
    @parameterized.expand(CASES)
    def test_event_kind_and_kind_q_agree(
        self, _name: str, origin_product: str | None, actions: Any, kind: WorkflowKind, channels: list[str]
    ) -> None:
        flow = HogFlow.objects.create(team=self.team, name=_name, origin_product=origin_product, actions=actions)

        assert lifecycle_event_properties(origin_product, flow.actions, {"type": "schedule"}) == {
            "has_messaging_step": bool(channels),
            "channels": channels,
            "kind": kind,
            "trigger_type": "schedule",
        }
        matched_by = {
            kind_set for kind_set in KIND_SETS if HogFlow.objects.filter(pk=flow.pk).filter(kind_q(kind_set)).exists()
        }
        assert matched_by == {kind_set for kind_set in KIND_SETS if kind in kind_set}


class TestLifecycleTriggerType(SimpleTestCase):
    @parameterized.expand(
        [
            ("known_kind", {"type": "event"}, "event"),
            ("another_known_kind", {"type": "data-warehouse-table"}, "data-warehouse-table"),
            ("unknown_kind", {"type": "made_up"}, None),
            ("known_kind_with_a_space", {"type": "event "}, None),
            ("non_string_kind", {"type": 7}, None),
            ("kind_as_a_list", {"type": ["event"]}, None),
            ("no_kind", {"filters": {}}, None),
            ("no_trigger", None, None),
        ]
    )
    def test_trigger_type_is_a_known_trigger_kind_or_null(
        self, _name: str, trigger: dict[str, Any] | None, trigger_type: str | None
    ) -> None:
        assert lifecycle_event_properties(None, [], trigger)["trigger_type"] == trigger_type
