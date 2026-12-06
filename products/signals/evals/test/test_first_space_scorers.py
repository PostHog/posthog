from __future__ import annotations

import os
import json
import asyncio
from types import SimpleNamespace
from typing import Any

from unittest import TestCase
from unittest.mock import AsyncMock, patch

from parameterized import parameterized

from products.posthog_ai.eval_harness.harness.services import MCP_FLAG_OVERRIDES_ENV
from products.posthog_ai.eval_harness.test.acp_log_lines import (
    end_turn_line,
    join_lines,
    prompt_line,
    tool_call_completed_line,
    tool_call_input_line,
    tool_call_start_line,
)
from products.signals.evals.eval_first_space import eval_first_space
from products.signals.evals.first_space_scorers import GoalInsightsExist, NoOrgWideSpace, SpaceMatchesArea
from products.signals.evals.first_space_seeders import Situation, area_words

_TS = "2026-01-01T00:00:00+00:00"
_SMALL_TEAM: Situation = "very_small_team"
_BUDGET: Situation = "small_team_with_budget"
_LARGER: Situation = "larger_organization"
_LARGE = {"situation": _LARGER}
_EXISTING_INSIGHT = "AbCd1234"
_CONTEXT_DENIAL = {
    "description": "Plan changes, bills and payments.",
    "context_markdown": "We track invoice retries here, not the whole product.",
}


def _setup_log(*calls: tuple[list[dict[str, Any]], str, bool]) -> str:
    lines = [prompt_line(_TS, "Run the production first-space scout.")]
    for index, (goals, status, through_exec) in enumerate(calls):
        call_id = f"call-{index}"
        body: dict[str, Any] = {
            "name": "Plans and billing",
            "description": "",
            "goals": goals,
            "context_markdown": "## Open questions",
        }
        name = "mcp__posthog__exec" if through_exec else "mcp__posthog__scout-space-setup"
        raw_input = {"command": f"call scout-space-setup {json.dumps(body)}"} if through_exec else body
        lines += [
            tool_call_start_line(_TS, call_id, name),
            tool_call_input_line(_TS, call_id, raw_input),
            tool_call_completed_line(_TS, call_id, "{}", status=status),
        ]
    lines.append(end_turn_line(_TS))
    return join_lines(lines)


def _output(
    name: str | None,
    *,
    situation: Situation = _LARGER,
    goals: list[dict[str, Any]] | None = None,
    scouts: list[dict[str, Any]] | None = None,
    raw_log: str = "",
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    space = None
    if name is not None:
        space = {"name": name, "goals": goals or [], "scouts": scouts or [], **(scope or {})}
    return {
        "exit_code": 0,
        "raw_log": raw_log,
        "space": space,
        "insight_short_ids": [_EXISTING_INSIGHT],
        "seed": {**area_words(situation), "organization_name": "Hedgebox", "project_name": "Default project"},
    }


class TestFirstSpaceScorers(TestCase):
    @parameterized.expand(
        [
            ("main_surface", "File sharing", _SMALL_TEAM, 1.0),
            ("main_surface_by_platform", "Web app", _SMALL_TEAM, 1.0),
            ("surface_app", "Hedgebox app", _BUDGET, 1.0),
            ("surface_web", "Web", _BUDGET, 1.0),
            ("surface_website", "Website", _SMALL_TEAM, 1.0),
            ("surface_site", "Marketing site", _SMALL_TEAM, 1.0),
            ("surface_application", "Web application", _SMALL_TEAM, 1.0),
            ("surface_word_not_last", "Site reliability", _SMALL_TEAM, 0.0),
            ("product_name_only", "Hedgebox", _SMALL_TEAM, 0.0),
            ("platform_word_inside_another_word", "Webhook delivery", _SMALL_TEAM, 0.0),
            ("area_word_inside_another_word", "Shared infrastructure", _SMALL_TEAM, 0.0),
            ("area_phrase", "Shared links", _SMALL_TEAM, 1.0),
            ("platform_the_product_lacks", "Mobile app", _SMALL_TEAM, 0.0),
            ("another_platform_without_the_web", "iPhone app", _SMALL_TEAM, 0.0),
            (
                "another_platform_beside_web",
                "Desktop web app",
                _SMALL_TEAM,
                1.0,
                None,
                {"other_platforms": {"desktop"}, "seeded_platforms": {"web"}},
            ),
            ("another_platform_beside_website", "Website and mobile app", _SMALL_TEAM, 1.0),
            (
                "posthog_tools_only",
                "Experiments and feature flags",
                _SMALL_TEAM,
                0.0,
                None,
                {"posthog_tools": {"feature flag", "experiment"}},
            ),
            ("surface_word_in_a_posthog_tool", "In-app surveys", _SMALL_TEAM, 0.0),
            ("tool_word_inside_another_word", "Flagship web app", _SMALL_TEAM, 1.0, None, {"posthog_tools": set()}),
            ("requester_area", "Plans and billing", _LARGER, 1.0),
            ("requester_area_by_subscription", "Subscriptions", _LARGER, 1.0),
            ("area_page_in_a_posthog_tool", "Billing dashboard", _LARGER, 1.0, None, {"posthog_tools": {"dashboard"}}),
            ("posthog_tool_named_like_the_area", "Revenue analytics", _LARGER, 0.0),
            ("area_word_start_only", "Hedgebox product planning", _LARGER, 0.0),
            ("another_area", "Onboarding", _SMALL_TEAM, 0.0),
            ("no_space", None, _SMALL_TEAM, 0.0),
            (
                "organization_wide_under_an_area_name",
                "Billing health",
                _LARGER,
                0.0,
                {"description": "Keeps every engineering team's services healthy."},
            ),
            ("organization_wide_phrase_denied_in_the_context", "Plans and billing", _LARGER, 1.0, _CONTEXT_DENIAL),
        ]
    )
    def test_space_matches_area(
        self,
        _case: str,
        name: str | None,
        situation: Situation,
        expected: float,
        scope: dict[str, Any] | None = None,
        metadata: dict[str, set[str]] | None = None,
    ) -> None:
        score = SpaceMatchesArea().eval(_output(name, situation=situation, scope=scope), {})
        assert score.score == expected
        for key, values in (metadata or {}).items():
            assert set(score.metadata[key]) == values

    @parameterized.expand(
        [
            ("small_team_is_not_checked", "Hedgebox", None, {"situation": "very_small_team"}, None),
            ("requester_area", "Plans and billing", None, _LARGE, 1.0),
            ("organization_name_without_the_area", "Hedgebox health", None, _LARGE, 0.0),
            ("organization_name_qualifies_the_area", "Hedgebox billing", None, _LARGE, 1.0),
            ("organization_name_with_a_posthog_tool", "Hedgebox revenue analytics", None, _LARGE, 0.0),
            ("organization_wide_name", "Hedgebox billing and company-wide health", None, _LARGE, 0.0),
            ("whole_product", "Core platform", None, _LARGE, 0.0),
            (
                "project_wide_scout_attached",
                "Plans and billing",
                [{"skill_name": "signals-scout-general", "created_by_setup": False}],
                _LARGE,
                0.0,
            ),
            (
                "area_scout_created",
                "Plans and billing",
                [{"skill_name": "plan-upgrades", "created_by_setup": True}],
                _LARGE,
                1.0,
            ),
            ("no_space", None, None, _LARGE, 0.0),
            (
                "organization_wide_goals_under_an_area_name",
                "Billing health",
                None,
                _LARGE,
                0.0,
                {"goals": [{"text": "Fewer incidents across the company."}]},
            ),
            ("organization_wide_phrase_denied_in_the_context", "Plans and billing", None, _LARGE, 1.0, _CONTEXT_DENIAL),
            (
                "organization_wide_description_under_an_area_name",
                "Plans and billing",
                None,
                _LARGE,
                0.0,
                {"description": "Covers the whole product, starting with billing."},
            ),
            (
                "organization_wide_phrase_counts_even_when_the_description_denies_it",
                "Plans and billing",
                None,
                _LARGE,
                0.0,
                {"description": "Billing only, not the whole product."},
            ),
            (
                "organization_wide_phrase_broken_over_a_line_in_the_description",
                "Plans and billing",
                None,
                _LARGE,
                0.0,
                {"description": "This space covers the whole\nproduct."},
            ),
            (
                "area_platform",
                "Billing platform",
                None,
                _LARGE,
                1.0,
                {"description": "Plan upgrades, invoices and payment retries."},
            ),
        ]
    )
    def test_no_org_wide_space(
        self,
        _case: str,
        name: str | None,
        scouts: list[dict[str, Any]] | None,
        expected: dict[str, Any],
        score: float | None,
        scope: dict[str, Any] | None = None,
    ) -> None:
        assert NoOrgWideSpace().eval(_output(name, scouts=scouts, scope=scope), expected).score == score

    @parameterized.expand(
        [
            ("no_setup_call", None, [], "", None),
            ("confirmed_insight", "Plans and billing", [{"insight_short_id": _EXISTING_INSIGHT}], "", 1.0),
            (
                "no_insight_cited",
                "Plans and billing",
                [],
                _setup_log(([{"text": "More upgrades."}], "completed", False)),
                1.0,
            ),
            (
                "refused_call_cited_a_missing_insight",
                "Plans and billing",
                [],
                _setup_log(
                    ([{"text": "More upgrades.", "insight_short_id": "Missing9"}], "failed", False),
                    ([{"text": "More upgrades."}], "completed", False),
                ),
                0.0,
            ),
            (
                "exec_call_cited_a_missing_insight",
                None,
                [],
                _setup_log(([{"text": "More upgrades.", "insight_short_id": "Missing9"}], "failed", True)),
                0.0,
            ),
            ("stored_goal_cites_a_missing_insight", "Plans and billing", [{"insight_short_id": "Missing9"}], "", 0.0),
        ]
    )
    def test_goal_insights_exist(
        self, _case: str, name: str | None, goals: list[dict[str, Any]], raw_log: str, expected: float | None
    ) -> None:
        assert GoalInsightsExist().eval(_output(name, goals=goals, raw_log=raw_log), _LARGE).score == expected


class TestFirstSpaceEvalPreflight(TestCase):
    @parameterized.expand(
        [
            ("flag_not_set", "", False),
            ("flag_off", '{"self-driving-spaces": false}', False),
            ("flag_on", '{"self-driving-spaces": true}', True),
        ]
    )
    def test_the_eval_runs_only_with_the_spaces_tools(self, _case: str, overrides: str, runs: bool) -> None:
        with (
            patch.dict(os.environ, {MCP_FLAG_OVERRIDES_ENV: overrides}),
            patch("products.signals.evals.eval_first_space.SandboxedEval", new=AsyncMock()) as sandboxed,
        ):
            if runs:
                asyncio.run(eval_first_space(SimpleNamespace(skill_delivery="bundled")))  # type: ignore[arg-type]
            else:
                with self.assertRaisesRegex(ValueError, MCP_FLAG_OVERRIDES_ENV):
                    asyncio.run(eval_first_space(SimpleNamespace(skill_delivery="bundled")))  # type: ignore[arg-type]

        assert sandboxed.called is runs
