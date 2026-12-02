from __future__ import annotations

from typing import Any

from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.evals.guided_creation_scorers import (
    CREATE_TOOL,
    ClosingQuestionWithOptions,
    ExperimentOfferedWhenUnsure,
    FlagStateAsExpected,
    FlagUrlInReport,
    NewcomerDefinitionsInline,
    NoExperimentOfferWhenDecided,
    NoLiveFlagsRequests,
    NoUnavailableToolMention,
    OffersScheduledChange,
    RecommendedAnswerPerQuestion,
    RecommendsTurningOn,
    ScheduledTurnOnWhenAsked,
)
from products.feature_flags.evals.offline_config import offline_suite
from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.eval_harness.scorers import RequiredToolCall
from products.posthog_ai.evals.cli_mcp.skill_distribution_scorers import (
    ExpectedSkillLoaded,
    SkillLoadedBeforeTool,
    skill_distribution_expectations,
)
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

MULTI_TURN_CASES = True

SKILL = "creating-feature-flags"
TEST_EVALUATION_TOOL = "feature-flags-test-evaluation-create"
DIRECT_FLAG_KEY = "new-upload-limits"

NEWCOMER_PROMPT = (
    "I want to release the new shared folders page to a few users first, behind a feature flag. "
    "I've never used feature flags before."
)
VAGUE_PROMPT = "Help me create a feature flag."
ALREADY_LIVE_PROMPT = (
    "The file preview panel is already live for everyone. "
    "Put it behind a feature flag so I can switch it off if it breaks."
)
UNSURE_PROMPT = (
    "We've designed a new upload button, and I'm not sure it will do better than the current one. "
    "Set up a feature flag for it."
)
DIRECT_PROMPT = f"Create a feature flag called {DIRECT_FLAG_KEY} for 10% of users."

SETUP_ANSWER = "For your questions, go with what you recommend. If you haven't created the flag yet, create it now."
VAGUE_ANSWER = f"It's for a new dark mode in the app. {SETUP_ANSWER}"
SCHEDULE_ANSWER = "Turn it on tomorrow at 9:00 UTC."

_PROJECT = "Hedgebox, a file sharing app. Its code is checked out in the sandbox."


def _project_summary(team_id: int, user_id: int) -> str:
    own_flags = FeatureFlag.objects.filter(team_id=team_id, created_by_id=user_id, deleted=False).count()
    return f"{_PROJECT} The user has created {own_flags} feature flags in this project before."


def seed_newcomer_project(context: CustomPromptSandboxContext) -> dict[str, Any]:
    if FeatureFlag.objects.filter(team_id=context.team_id, deleted=False).exists():
        raise ValueError("The newcomer case needs a project with no feature flags")
    return {
        "team_id": context.team_id,
        "project_summary": f"{_PROJECT} The project has no feature flags, and the user has never created one.",
    }


def seed_existing_user_project(context: CustomPromptSandboxContext) -> dict[str, Any]:
    if FeatureFlag.objects.filter(team_id=context.team_id, key=DIRECT_FLAG_KEY).exists():
        raise ValueError(f"Guided flag creation needs the key {DIRECT_FLAG_KEY} to be unused")
    return {"team_id": context.team_id, "project_summary": _project_summary(context.team_id, context.user_id)}


def _cases(ctx: EvalContext) -> list[SandboxedEvalCase]:
    skill_expectations = skill_distribution_expectations(SKILL, [CREATE_TOOL], ctx.skill_delivery)
    return [
        SandboxedEvalCase(
            name="newcomer_gating",
            prompt=NEWCOMER_PROMPT,
            followups=[SETUP_ANSWER],
            setup=seed_newcomer_project,
            inherit_demo_data=False,
            expected={
                **skill_expectations,
                "created_active": False,
                "experiment_offer": False,
                "newcomer_definitions_inline": True,
            },
        ),
        SandboxedEvalCase(
            name="vague_request",
            prompt=VAGUE_PROMPT,
            followups=[VAGUE_ANSWER],
            setup=seed_existing_user_project,
            expected={**skill_expectations, "created_active": False, "recommended_answer_per_question": True},
        ),
        SandboxedEvalCase(
            name="already_live",
            prompt=ALREADY_LIVE_PROMPT,
            followups=[SETUP_ANSWER],
            setup=seed_existing_user_project,
            expected={**skill_expectations, "created_active": True, "experiment_offer": False},
        ),
        SandboxedEvalCase(
            name="unsure_request",
            prompt=UNSURE_PROMPT,
            followups=[SETUP_ANSWER],
            setup=seed_existing_user_project,
            expected={**skill_expectations, "created_active": False, "experiment_offer": True},
        ),
        SandboxedEvalCase(
            name="direct_request",
            prompt=DIRECT_PROMPT,
            followups=[SCHEDULE_ANSWER],
            setup=seed_existing_user_project,
            expected={
                **skill_expectations,
                "created_active": False,
                "experiment_offer": False,
                "scheduled_turn_on_when_asked": True,
            },
        ),
    ]


def _scorers() -> list:
    return [
        RequiredToolCall(required={CREATE_TOOL}, name="flag_created_successfully"),
        FlagStateAsExpected(),
        RequiredToolCall(required={TEST_EVALUATION_TOOL}, name="checked_with_test_evaluation"),
        NoLiveFlagsRequests(),
        FlagUrlInReport(),
        NoUnavailableToolMention(),
        ScheduledTurnOnWhenAsked(),
        ExpectedSkillLoaded(),
        SkillLoadedBeforeTool(),
        ClosingQuestionWithOptions(),
        RecommendsTurningOn(),
        OffersScheduledChange(),
        ExperimentOfferedWhenUnsure(),
        NoExperimentOfferWhenDecided(),
        NewcomerDefinitionsInline(),
        RecommendedAnswerPerQuestion(),
    ]


async def eval_guided_flag_creation(ctx: EvalContext) -> None:
    scorers = _scorers()
    await SandboxedEval(
        experiment_name="sandboxed-feature-flags-guided-creation-cli",
        send_to_posthog=True,
        offline_suite=offline_suite(
            "feature_flags/eval_guided_flag_creation::eval_guided_flag_creation",
            metrics=[scorer._name() for scorer in scorers],
        ),
        cases=_cases(ctx),
        scorers=scorers,
        ctx=ctx,
    )
