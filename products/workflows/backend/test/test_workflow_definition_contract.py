import copy
import json
from pathlib import Path
from typing import Any

from posthog.test.base import BaseTest

from parameterized import parameterized
from rest_framework.fields import ChoiceField

from posthog.models.team.team import Team

from products.workflows.backend.models.hog_flow.hog_flow import SUPPORTED_ACTION_TYPES, TRIGGER_TYPES
from products.workflows.backend.presentation.views.hog_flow import HogFlowActionSerializer

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "crosslang" / "workflow_definitions.json").read_text()
)["cases"]
RUNTIMES = ("django", "node", "frontend")


def _error_paths(errors: Any, prefix: str = "") -> set[str]:
    if isinstance(errors, dict):
        return {path for key, value in errors.items() for path in _error_paths(value, f"{prefix}{key}.")}
    return {prefix.rstrip(".")}


def _stored_draft_step_context(action: dict[str, Any], team: Team) -> dict[str, Any]:
    context: dict[str, Any] = {"is_draft": True, "get_team": lambda: team}
    if action.get("type") == "ab_test" and "id" in action and "config" in action:
        context["stored_ab_test_configs"] = {action["id"]: copy.deepcopy(action["config"])}
    if action.get("type") == "email_sandbox" and "id" in action:
        context["stored_sandbox_action_ids"] = {action["id"]}
    return context


class TestWorkflowDefinitionContract(BaseTest):
    @parameterized.expand([(c["name"], c) for c in CASES])
    def test_serializer_matches_the_shared_verdict(self, _name: str, case: dict[str, Any]) -> None:
        action = copy.deepcopy(case["action"])
        serializer = HogFlowActionSerializer(data=action, context=_stored_draft_step_context(action, self.team))
        valid = serializer.is_valid()

        verdict = "accept" if valid else "reject"
        paths = set() if valid else _error_paths(serializer.errors)
        assert (verdict, paths) == (
            case["expect"]["django"],
            set(case.get("reject_paths", {}).get("django", [])),
        ), serializer.errors
        if valid and isinstance(case["action"].get("output_variable"), str):
            assert serializer.validated_data["output_variable"] == {"key": case["action"]["output_variable"]}

    def test_canonical_actions_cover_every_supported_action_type(self) -> None:
        types = [c["action"]["type"] for c in CASES if c["group"] == "canonical_action"]

        type_field = HogFlowActionSerializer().fields["type"]

        assert isinstance(type_field, ChoiceField)
        assert len(types) == len(set(types))
        assert {*types, "trigger"} == set(type_field.choices) == set(SUPPORTED_ACTION_TYPES)

    def test_canonical_triggers_cover_every_trigger_type(self) -> None:
        types = [c["action"]["config"]["type"] for c in CASES if c["group"] == "canonical_trigger"]

        assert len(types) == len(set(types))
        assert set(types) == set(TRIGGER_TYPES)

    def test_cases_are_well_formed(self) -> None:
        names = [c["name"] for c in CASES]
        assert len(names) == len(set(names))
        for case in CASES:
            assert case["group"] in {"canonical_trigger", "canonical_action", "legacy", "drift", "negative"}
            if case["group"].startswith("canonical_"):
                assert all(case["expect"][r] == "accept" for r in RUNTIMES), f"{case['name']} is canonical but drifts"
            for runtime in RUNTIMES:
                rejects = case.get("reject_paths", {}).get(runtime)
                if case["expect"][runtime] == "reject":
                    assert rejects, f"{case['name']} rejects on {runtime} without saying where"
                else:
                    assert rejects is None, f"{case['name']} accepts on {runtime} but lists reject paths"
