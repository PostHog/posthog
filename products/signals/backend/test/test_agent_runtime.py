from __future__ import annotations

import json

from unittest.mock import patch

from parameterized import parameterized

from products.signals.backend.agent_runtime import DEFAULT_RUNTIME, AgentRuntime, resolve_agent_runtime

_READ_PATH = "products.signals.backend.agent_runtime._read_flag_payload"
_PAYLOAD_FN_PATH = "products.signals.backend.agent_runtime.posthoganalytics.get_feature_flag_payload"

# Team 2: research → full Codex swap; every other step → model-only (sonnet, still Claude runtime).
# Wildcard team: only `scout` is overridden (no step wildcard).
_PAYLOAD = {
    "team_configs": {
        "2": {
            "steps": {
                "research": {"runtime_adapter": "codex", "model": "gpt-5.5", "reasoning_effort": "xhigh"},
                "*": {"model": "claude-sonnet-4-6"},
            }
        },
        "*": {"steps": {"scout": {"runtime_adapter": "codex", "model": "gpt-5.5"}}},
    }
}

_CODEX = AgentRuntime(runtime_adapter="codex", model="gpt-5.5", reasoning_effort="xhigh")
_SONNET_MODEL_ONLY = AgentRuntime(runtime_adapter=None, model="claude-sonnet-4-6", reasoning_effort=None)
_CODEX_NO_EFFORT = AgentRuntime(runtime_adapter="codex", model="gpt-5.5", reasoning_effort=None)
_SOL_HIGH = AgentRuntime(runtime_adapter="codex", model="gpt-6-sol", reasoning_effort="high")
_LUNA_FLEX = AgentRuntime(runtime_adapter="codex", model="gpt-6-luna", reasoning_effort="medium", service_tier="flex")


class TestResolveAgentRuntime:
    @parameterized.expand(
        [
            # team-specific + step-specific wins
            ("team_step_exact", 2, "research", _CODEX),
            # team-specific step-wildcard beats the wildcard team's specific step
            ("team_step_wildcard_over_wildcard_team", 2, "scout", _SONNET_MODEL_ONLY),
            ("team_step_wildcard_for_unlisted_step", 2, "repo_selection", _SONNET_MODEL_ONLY),
            # wildcard team applies when the team isn't listed
            ("wildcard_team_step_exact", 999, "scout", _CODEX_NO_EFFORT),
            # unlisted step under wildcard team with no step-wildcard → default
            ("wildcard_team_step_missing", 999, "research", DEFAULT_RUNTIME),
            ("rubrics_default", 999, "scout_rubrics", _SOL_HIGH),
            ("rubrics_wildcard_override", 2, "scout_rubrics", _SONNET_MODEL_ONLY),
            ("repo_selection_default", 999, "repo_selection", _LUNA_FLEX),
        ]
    )
    def test_resolution_precedence(self, _name: str, team_id: int, step: str, expected: AgentRuntime) -> None:
        with patch(_READ_PATH, return_value=_PAYLOAD):
            assert resolve_agent_runtime(team_id, step) == expected

    @parameterized.expand(
        [
            ("payload_none", None, "research", DEFAULT_RUNTIME),
            ("payload_not_dict", ["nope"], "research", DEFAULT_RUNTIME),
            ("missing_team_configs", {"other": {}}, "research", DEFAULT_RUNTIME),
            ("team_configs_not_dict", {"team_configs": ["nope"]}, "research", DEFAULT_RUNTIME),
            (
                "step_block_not_dict",
                {"team_configs": {"2": {"steps": {"research": "codex"}}}},
                "research",
                DEFAULT_RUNTIME,
            ),
            ("rubrics_payload_none", None, "scout_rubrics", _SOL_HIGH),
            (
                "rubrics_empty_block",
                {"team_configs": {"2": {"steps": {"scout_rubrics": {}}}}},
                "scout_rubrics",
                _SOL_HIGH,
            ),
            (
                "rubrics_malformed_block",
                {"team_configs": {"2": {"steps": {"scout_rubrics": "codex"}}}},
                "scout_rubrics",
                _SOL_HIGH,
            ),
        ]
    )
    def test_malformed_payload_falls_back_to_default(
        self, _name: str, payload: object, step: str, expected: AgentRuntime
    ) -> None:
        with patch(_READ_PATH, return_value=payload):
            assert resolve_agent_runtime(2, step) == expected

    @parameterized.expand([("research",), ("scout_rubrics",)])
    def test_non_string_field_is_dropped_not_fatal(self, step: str) -> None:
        # A bad reasoning_effort must not un-set the otherwise-valid model/runtime.
        payload = {
            "team_configs": {
                "2": {"steps": {step: {"runtime_adapter": "codex", "model": "gpt-5.5", "reasoning_effort": 5}}}
            }
        }
        with patch(_READ_PATH, return_value=payload):
            assert resolve_agent_runtime(2, step) == _CODEX_NO_EFFORT

    def test_service_tier_resolves_alongside_the_runtime_triple(self) -> None:
        payload = {
            "team_configs": {
                "2": {"steps": {"research": {"runtime_adapter": "codex", "model": "gpt-5.5", "service_tier": "flex"}}}
            }
        }
        with patch(_READ_PATH, return_value=payload):
            assert resolve_agent_runtime(2, "research") == AgentRuntime(
                runtime_adapter="codex", model="gpt-5.5", reasoning_effort=None, service_tier="flex"
            )

    @parameterized.expand([("non_string", True), ("unknown", "turbo"), ("typo", "flx")])
    def test_bad_service_tier_is_dropped_not_fatal(self, _name: str, bad_tier: object) -> None:
        # The agent server forwards the tier verbatim as the gateway's control header, which fails
        # closed on an unknown value, so a payload typo would 400 every request of the run.
        payload = {
            "team_configs": {
                "2": {"steps": {"research": {"runtime_adapter": "codex", "model": "gpt-5.5", "service_tier": bad_tier}}}
            }
        }
        with patch(_READ_PATH, return_value=payload):
            assert resolve_agent_runtime(2, "research") == _CODEX_NO_EFFORT

    def test_payload_served_as_json_string_is_parsed(self) -> None:
        with patch(_PAYLOAD_FN_PATH, return_value=json.dumps(_PAYLOAD)):
            assert resolve_agent_runtime(2, "research") == _CODEX

    @parameterized.expand([("research", DEFAULT_RUNTIME), ("scout_rubrics", _SOL_HIGH), ("repo_selection", _LUNA_FLEX)])
    def test_flag_read_failure_falls_back_to_default(self, step: str, expected: AgentRuntime) -> None:
        with patch(_PAYLOAD_FN_PATH, side_effect=RuntimeError("flag service down")):
            assert resolve_agent_runtime(2, step) == expected


class TestResearchModelSelection:
    @parameterized.expand(
        [
            (
                "treatment",
                "test",
                {"runtime_adapter": "codex", "model": "gpt-5.5", "service_tier": "flex"},
                "research",
                {},
                AgentRuntime(runtime_adapter="codex", model="gpt-5.5", service_tier="flex"),
            ),
            ("json_payload", "test", '{"runtime_adapter":"codex","model":"gpt-5.5"}', "research", {}, _CODEX_NO_EFFORT),
            ("control", "control", {}, "research", {}, _SONNET_MODEL_ONLY),
            ("disabled", False, {}, "research", {}, _SONNET_MODEL_ONLY),
            ("not_loaded", None, {}, "research", {}, _SONNET_MODEL_ONLY),
            ("empty_variant", "", {}, "research", {}, _SONNET_MODEL_ONLY),
            ("missing_payload", "test", None, "research", {}, _SONNET_MODEL_ONLY),
            ("invalid_json", "test", "{", "research", {}, _SONNET_MODEL_ONLY),
            ("list_payload", "test", [], "research", {}, _SONNET_MODEL_ONLY),
            ("missing_adapter", "test", {"model": "gpt-5.5"}, "research", {}, _SONNET_MODEL_ONLY),
            (
                "invalid_adapter",
                "test",
                {"runtime_adapter": [], "model": "gpt-5.5"},
                "research",
                {},
                _SONNET_MODEL_ONLY,
            ),
            ("missing_model", "test", {"runtime_adapter": "codex"}, "research", {}, _SONNET_MODEL_ONLY),
            ("blank_model", "test", {"runtime_adapter": "codex", "model": " "}, "research", {}, _SONNET_MODEL_ONLY),
            (
                "invalid_effort",
                "test",
                {"runtime_adapter": "codex", "model": "gpt-5.5", "reasoning_effort": []},
                "research",
                {},
                _SONNET_MODEL_ONLY,
            ),
            (
                "invalid_tier",
                "test",
                {"runtime_adapter": "codex", "model": "gpt-5.5", "service_tier": {}},
                "research",
                {},
                _SONNET_MODEL_ONLY,
            ),
            (
                "team_pin",
                "test",
                {"runtime_adapter": "codex", "model": "gpt-5.5"},
                "research",
                {"research": {"model": "claude-sonnet-4-6"}},
                _SONNET_MODEL_ONLY,
            ),
            (
                "team_wildcard_pin",
                "test",
                {"runtime_adapter": "codex", "model": "gpt-5.5"},
                "research",
                {"*": {"model": "claude-sonnet-4-6"}},
                _SONNET_MODEL_ONLY,
            ),
            (
                "empty_team_pin",
                "test",
                {"runtime_adapter": "codex", "model": "gpt-5.5"},
                "research",
                {"research": {}},
                DEFAULT_RUNTIME,
            ),
            (
                "other_step",
                "test",
                {"runtime_adapter": "codex", "model": "gpt-5.5"},
                "implementation",
                {},
                _SONNET_MODEL_ONLY,
            ),
        ]
    )
    def test_experiment_resolution(
        self,
        _name: str,
        variant: object,
        variant_payload: object,
        step: str,
        team_steps: dict,
        expected: AgentRuntime,
    ) -> None:
        pipeline = {"team_configs": {"2": {"steps": team_steps}, "*": {"steps": {"*": {"model": "claude-sonnet-4-6"}}}}}

        def payload_for_flag(key: str, distinct_id: str, match_value: object) -> object:
            if key == "signals-pipeline-models":
                return pipeline
            return variant_payload

        with (
            patch(_PAYLOAD_FN_PATH, side_effect=payload_for_flag),
            patch("products.signals.backend.agent_runtime.posthoganalytics.get_feature_flag", return_value=variant),
        ):
            assert resolve_agent_runtime(2, step) == expected

    def test_assignment_uses_a_stable_team_identity(self) -> None:
        identities: list[str] = []

        def variant_for_team(key: str, distinct_id: str, **kwargs: object) -> str:
            identities.append(distinct_id)
            return "test" if distinct_id == "signals-research-team-2" else "control"

        def payload_for_variant(key: str, distinct_id: str, match_value: object) -> object:
            if key == "signals-pipeline-models":
                return {"team_configs": {"*": {"steps": {"research": {"model": "claude-sonnet-4-6"}}}}}
            return {"runtime_adapter": "codex", "model": "gpt-5.5"} if match_value == "test" else {}

        with (
            patch(_PAYLOAD_FN_PATH, side_effect=payload_for_variant),
            patch(
                "products.signals.backend.agent_runtime.posthoganalytics.get_feature_flag", side_effect=variant_for_team
            ),
        ):
            assert [resolve_agent_runtime(team_id, "research") for team_id in (2, 3, 2)] == [
                _CODEX_NO_EFFORT,
                _SONNET_MODEL_ONLY,
                _CODEX_NO_EFFORT,
            ]
        assert identities == ["signals-research-team-2", "signals-research-team-3", "signals-research-team-2"]

    def test_experiment_read_failure_keeps_the_pipeline_pin(self) -> None:
        with (
            patch(
                _PAYLOAD_FN_PATH,
                return_value={"team_configs": {"*": {"steps": {"research": {"model": "claude-sonnet-4-6"}}}}},
            ),
            patch(
                "products.signals.backend.agent_runtime.posthoganalytics.get_feature_flag",
                side_effect=RuntimeError("unavailable"),
            ),
        ):
            assert resolve_agent_runtime(2, "research") == _SONNET_MODEL_ONLY
