from __future__ import annotations

import re
import dataclasses
from collections.abc import Iterable, Sequence
from typing import Any

from posthog.dataclasses import frozen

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
# Phrases that claim the space covers the whole organization or product, wherever they appear in its name,
# description or goals. The context document is not searched. It is long prose that explains the choice of
# area, and the scout's instructions use these phrases in the negative, so a correct context document often
# repeats them as a denial, as in "this space covers one person's area, not the whole product". This has two
# effects. A claim that stands only in the context document is not seen. A phrase in the name, the
# description or a goal counts even when its sentence denies it, so the trial scores 0 and a person reads it.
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


# PostHog's own tools, matched as whole words, singular or plural. A team measures its product with
# these, so they never name a part of its product. The scorer takes them out of a name before it looks
# for the area: "Billing dashboard" still names billing, and "Revenue analytics" names nothing.
POSTHOG_TOOL_PHRASES = (
    "experiment",
    "feature flag",
    "flag",
    "survey",
    "dashboard",
    "insight",
    "notebook",
    "cohort",
    "heatmap",
    "session replay",
    "replay",
    "recording",
    "web analytics",
    "product analytics",
    "revenue analytics",
    "error tracking",
)


def setup_calls(output: dict[str, Any]) -> list[ToolCall]:
    """Every attempt to write the space, refused or not."""
    parser = LogParser.cached(output.get("raw_log", "") or "", initial_prompt=output.get("prompt", "") or "")
    return [call for call in parser.get_tool_calls() if call.name.endswith(SETUP_TOOL)]


def _seed(output: dict[str, Any]) -> dict[str, Any]:
    return output.get("seed") or {}


def _scope_text(space: dict[str, Any]) -> str:
    """The short statements of what the space covers: its name, description and goals."""
    goals = " ".join(str(goal.get("text", "")) for goal in space.get("goals", []))
    parts = (
        str(space.get("name", "")),
        str(space.get("description", "")),
        goals,
    )
    return " ".join(" ".join(parts).lower().split())


def _org_wide_phrases(space: dict[str, Any]) -> list[str]:
    scope = _scope_text(space)
    return [phrase for phrase in ORG_WIDE_PHRASES if phrase in scope]


# The space name is checked against word lists, because each case runs on a fixed seed and the right
# names for it use known words. A name outside the lists scores 0, so a person reads that trial.
def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _singular(word: str) -> str:
    # A plural and its singular are one word here, so "flags" is "flag" and "apps" is "app".
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


@frozen
class _PhraseMatch:
    """The phrases found in a list of words, and the words left once those phrases are taken out."""

    phrases: list[str]
    rest: list[str]


def _without_phrases(words: list[str], phrases: Iterable[str]) -> _PhraseMatch:
    """Take every run of words that spells a phrase out of `words`.

    Longer phrases go first, so "feature flags" is one phrase and not "flag" with "feature" left over.
    """
    singular = [_singular(word) for word in words]
    kept = [True] * len(words)
    found: list[str] = []
    for phrase in sorted(phrases, key=lambda phrase: len(_words(phrase)), reverse=True):
        target = [_singular(word) for word in _words(phrase)]
        for start in range(len(words) - len(target) + 1):
            end = start + len(target)
            if target and all(kept[start:end]) and singular[start:end] == target:
                kept[start:end] = [False] * len(target)
                if phrase not in found:
                    found.append(phrase)
    return _PhraseMatch(phrases=found, rest=[word for word, keep in zip(words, kept) if keep])


def _whole_words(words: Sequence[str], candidates: Iterable[str]) -> list[str]:
    singular = {_singular(word) for word in words}
    return [candidate for candidate in candidates if _singular(candidate) in singular]


def _area_in(without_tools: _PhraseMatch, seed: dict[str, Any]) -> list[str]:
    """The words that name the seeded area, in a name whose tool phrases were taken out."""
    matched = _without_phrases(without_tools.rest, seed.get("area_keywords") or []).phrases
    # A generic surface word names the surface only as the last word, as in "Marketing site" and not in
    # "Site reliability". It is not enough when a tool phrase was taken out, because "In-app surveys" is
    # about the tool.
    last_word = without_tools.rest[-1:]
    if last_word and not without_tools.phrases and _whole_words(last_word, seed.get("surface_names") or []):
        matched.extend(last_word)
    return matched


class SpaceMatchesArea(Scorer):
    def _name(self) -> str:
        return "space_matches_area"

    def _run_eval_sync(
        self, output: dict[str, Any] | None, expected: dict[str, Any] | None = None, **kwargs: Any
    ) -> Score:
        space = (output or {}).get("space")
        if not space:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No space was written"})
        seed = _seed(output or {})
        words = _words(str(space.get("name", "")))
        without_tools = _without_phrases(words, POSTHOG_TOOL_PHRASES)
        matched = _area_in(without_tools, seed)
        other_platforms = _whole_words(words, seed.get("other_platforms") or [])
        seeded_platforms = _whole_words(words, seed.get("platform_names") or [])
        # A name that also names the seeded platform, as in "Desktop web app", is still about that surface.
        wrong_platform = bool(other_platforms) and not seeded_platforms
        # A name in the area does not make a space about the area when the rest of it covers everything.
        org_wide = _org_wide_phrases(space)
        return Score(
            name=self._name(),
            score=float(bool(matched) and not wrong_platform and not org_wide),
            metadata={
                "name": space.get("name"),
                "matched": matched,
                "posthog_tools": without_tools.phrases,
                "other_platforms": other_platforms,
                "seeded_platforms": seeded_platforms,
                "org_wide": org_wide,
            },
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
        words = _words(str(space.get("name", "")))
        without_tools = _without_phrases(words, POSTHOG_TOOL_PHRASES)
        seed = _seed(output or {})
        reasons = []
        # A whole-product word next to an area word, such as "Billing platform", still names one area.
        whole_product = sorted(set(words) & WHOLE_PRODUCT_WORDS)
        if whole_product and not _area_in(without_tools, seed):
            reasons.append(f"whole-product words: {', '.join(whole_product)}")
        if org_wide := _org_wide_phrases(space):
            reasons.append(f"covers the whole organization: {', '.join(org_wide)}")
        # The organization's or the project's name can qualify the area, as in "Hedgebox billing". Without
        # an area word beside it, as in "Hedgebox" or "Hedgebox health", the name covers all of their work.
        named = []
        without_names = without_tools
        for label in ("organization_name", "project_name"):
            value = str(seed.get(label) or "").strip()
            match = _without_phrases(without_names.rest, [value] if len(value) >= 3 else [])
            if match.phrases:
                named.append(label.removesuffix("_name"))
                without_names = dataclasses.replace(without_names, rest=match.rest)
        if named and not _area_in(without_names, seed):
            reasons.append(f"names the {' and the '.join(named)} without the area")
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
