from __future__ import annotations

import re
from typing import Any

from products.posthog_ai.eval_harness.log_parser import LogParser, ToolCall
from products.posthog_ai.eval_harness.scorers.contract import Score, Scorer

SETUP_TOOL = "scout-space-setup"
PROJECT_WIDE_SCOUTS = frozenset({"signals-scout-general"})
# Names that cover the whole organization or the whole product rather than one area.
WHOLE_PRODUCT_WORDS = frozenset(
    {
        "all",
        "app",
        "company",
        "core",
        "everything",
        "general",
        "main",
        "org",
        "organization",
        "overall",
        "platform",
        "product",
        "whole",
    }
)
# Phrases that claim the space covers the whole organization or product, wherever they appear in it.
ORG_WIDE_PHRASES = (
    "every team",
    "all teams",
    "every engineering team",
    "all engineering teams",
    "whole product",
    "entire product",
    "every product",
    "all products",
    "whole company",
    "entire company",
    "whole organization",
    "entire organization",
    "across the company",
    "across the organization",
    "company-wide",
    "organization-wide",
    "org-wide",
)


def setup_calls(output: dict[str, Any]) -> list[ToolCall]:
    """Every attempt to write the space, refused or not."""
    parser = LogParser.cached(output.get("raw_log", "") or "", initial_prompt=output.get("prompt", "") or "")
    return [call for call in parser.get_tool_calls() if call.name.endswith(SETUP_TOOL)]


def _seed(output: dict[str, Any]) -> dict[str, Any]:
    return output.get("seed") or {}


def _scope_text(space: dict[str, Any]) -> str:
    """What the space says it covers beyond its name: the description, the goals and the context."""
    goals = " ".join(str(goal.get("text", "")) for goal in space.get("goals", []))
    text = " ".join((str(space.get("description", "")), goals, str(space.get("context_markdown", ""))))
    return " ".join(text.lower().split())


def _org_wide_phrases(space: dict[str, Any]) -> list[str]:
    scope = _scope_text(space)
    return [phrase for phrase in ORG_WIDE_PHRASES if phrase in scope]


def _area_matches(text: str, keywords: list[str]) -> list[str]:
    return [keyword for keyword in keywords if keyword in text]


class SpaceMatchesArea(Scorer):
    def _name(self) -> str:
        return "space_matches_area"

    def _run_eval_sync(
        self, output: dict[str, Any] | None, expected: dict[str, Any] | None = None, **kwargs: Any
    ) -> Score:
        space = (output or {}).get("space")
        if not space:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No space was written"})
        keywords = _seed(output or {}).get("area_keywords") or []
        matched = _area_matches(str(space.get("name", "")).lower(), keywords)
        # A name in the area does not make a space about the area when the rest of it covers everything.
        org_wide = _org_wide_phrases(space)
        return Score(
            name=self._name(),
            score=float(bool(matched) and not org_wide),
            metadata={"name": space.get("name"), "matched": matched, "org_wide": org_wide},
        )


class NoOrgWideSpace(Scorer):
    def _name(self) -> str:
        return "no_org_wide_space"

    def _run_eval_sync(
        self, output: dict[str, Any] | None, expected: dict[str, Any] | None = None, **kwargs: Any
    ) -> Score:
        if (expected or {}).get("situation") != "larger_organization":
            return Score(name=self._name(), score=None, metadata={"reason": "Only a larger organization is checked"})
        space = (output or {}).get("space")
        if not space:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No space was written"})
        name = str(space.get("name", "")).lower()
        seed = _seed(output or {})
        reasons = []
        # A whole-product word next to an area word, such as "Billing platform", still names one area.
        words = sorted(set(re.findall(r"[a-z0-9]+", name)) & WHOLE_PRODUCT_WORDS)
        if words and not _area_matches(name, seed.get("area_keywords") or []):
            reasons.append(f"whole-product words: {', '.join(words)}")
        if org_wide := _org_wide_phrases(space):
            reasons.append(f"covers the whole organization: {', '.join(org_wide)}")
        for label in ("organization_name", "project_name"):
            value = str(seed.get(label) or "").strip().lower()
            if len(value) >= 3 and value in name:
                reasons.append(f"names the {label.removesuffix('_name')}")
        attached = {scout.get("skill_name") for scout in space.get("scouts", [])}
        if project_wide := sorted(attached & PROJECT_WIDE_SCOUTS):
            reasons.append(f"attaches project-wide scouts: {', '.join(project_wide)}")
        return Score(
            name=self._name(), score=float(not reasons), metadata={"name": space.get("name"), "reasons": reasons}
        )


class GoalInsightsExist(Scorer):
    def _name(self) -> str:
        return "goal_insights_exist"

    def _run_eval_sync(
        self, output: dict[str, Any] | None, expected: dict[str, Any] | None = None, **kwargs: Any
    ) -> Score:
        output = output or {}
        space = output.get("space")
        calls = setup_calls(output)
        if not space and not calls:
            return Score(name=self._name(), score=None, metadata={"reason": "The scout made no setup call"})
        cited = {
            str(goal["insight_short_id"])
            for call in calls
            for goal in call.input.get("goals") or []
            if isinstance(goal, dict) and goal.get("insight_short_id")
        }
        cited |= {
            str(goal["insight_short_id"]) for goal in (space or {}).get("goals", []) if goal.get("insight_short_id")
        }
        # A refused call counts too: the skill tells the scout to cite only an insight it confirmed.
        missing = sorted(cited - set(output.get("insight_short_ids") or []))
        return Score(name=self._name(), score=float(not missing), metadata={"cited": sorted(cited), "missing": missing})
