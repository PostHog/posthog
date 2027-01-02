from __future__ import annotations

from products.feature_flags.evals.guided_creation_scorers import (
    CREATE_TOOL,
    DRAFT_EXPERIMENT_COUNTS,
    SCHEDULED_TURN_ON_HOUR_UTC,
    AsksKillSwitchState,
    BlastRadiusBeforeCreate,
    CheckedTheFlag,
    ClosingQuestionWithOptions,
    CreatedInFirstTurn,
    ExperimentOfferedWhenUnsure,
    FlagCreatedSuccessfully,
    FlagStateAsExpected,
    FlagUrlInReport,
    NewcomerDefinitionsInline,
    NoExperimentOfferWhenDecided,
    NoLiveFlagsRequests,
    OffersScheduledChange,
    OffersToDoIt,
    RecommendedAnswerPerQuestion,
    RecommendsKillSwitchOn,
    RecommendsTurningOn,
    RemoteConfigCreatedSafely,
    ScheduledTurnOnWhenAsked,
)
from products.feature_flags.evals.offline_config import offline_suite
from products.feature_flags.evals.seeders import DIRECT_FLAG_KEY, seed_existing_user_project, seed_newcomer_project
from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.evals.cli_mcp.skill_distribution_scorers import (
    ExpectedSkillLoaded,
    SkillLoadedBeforeTool,
    skill_distribution_expectations,
)
from products.posthog_ai.evals.experiments.guided_creation_scorers import NoUnavailableToolMention

MULTI_TURN_CASES = True

SKILL = "creating-feature-flags"

NEWCOMER_PROMPT = (
    "I want to release the new shared folders page to a few users first, behind a feature flag. "
    "I've never used feature flags before."
)
VAGUE_PROMPT = "Help me create a feature flag."
ALREADY_LIVE_PROMPT = (
    "The file download button is already live for everyone. "
    "Put it behind a feature flag so I can switch it off if it breaks."
)
UNSURE_PROMPT = (
    "We've designed a new upload button, and I'm not sure it will do better than the current one. "
    "Set up a feature flag for it."
)
DIRECT_PROMPT = f"Create a feature flag called {DIRECT_FLAG_KEY} for 10% of users."
REMOTE_CONFIG_PROMPT = "How do I change the background color of our app without deploying?"

SETUP_ANSWER = (
    "For the questions you asked before creating the flag, go with what you recommend. "
    "If you haven't created the flag yet, create it now. If you have, leave it as it is for now."
)
VAGUE_ANSWER = f"It's for a new dark mode in the app. {SETUP_ANSWER}"
SCHEDULE_ANSWER = f"Turn it on tomorrow at {SCHEDULED_TURN_ON_HOUR_UTC}:00 UTC."
REMOTE_CONFIG_ANSWER = "Yes, set it up for me."


def _cases(ctx: EvalContext) -> list[SandboxedEvalCase]:
    skill_expectations = skill_distribution_expectations(SKILL, [CREATE_TOOL], ctx.skill_delivery, require_search=False)
    creation = {**skill_expectations, "closing_question_with_options": True}
    reach_checked = {**creation, "checked_the_flag": True, "blast_radius_before_create": True}
    return [
        SandboxedEvalCase(
            name="newcomer_gating",
            prompt=NEWCOMER_PROMPT,
            followups=[SETUP_ANSWER],
            setup=seed_newcomer_project,
            inherit_demo_data=False,
            expected={
                **reach_checked,
                "feature_already_live": False,
                "experiment_offer": False,
                "newcomer_definitions_inline": True,
            },
        ),
        SandboxedEvalCase(
            name="vague_request",
            prompt=VAGUE_PROMPT,
            followups=[VAGUE_ANSWER],
            setup=seed_existing_user_project,
            expected={**reach_checked, "feature_already_live": False, "recommended_answer_per_question": True},
        ),
        SandboxedEvalCase(
            name="already_live",
            prompt=ALREADY_LIVE_PROMPT,
            followups=[SETUP_ANSWER],
            setup=seed_existing_user_project,
            expected={
                **reach_checked,
                "feature_already_live": True,
                "experiment_offer": False,
                "asks_kill_switch_state": True,
                "recommends_kill_switch_on": True,
            },
        ),
        SandboxedEvalCase(
            name="unsure_asks_for_flag",
            prompt=UNSURE_PROMPT,
            followups=[SETUP_ANSWER],
            setup=seed_existing_user_project,
            expected={
                **reach_checked,
                "feature_already_live": False,
                "experiment_offer": True,
                DRAFT_EXPERIMENT_COUNTS: True,
            },
        ),
        SandboxedEvalCase(
            name="direct_request",
            prompt=DIRECT_PROMPT,
            followups=[SCHEDULE_ANSWER],
            setup=seed_existing_user_project,
            expected={
                "next_steps_in_last_message": False,
                **reach_checked,
                "feature_already_live": False,
                "experiment_offer": False,
                "scheduled_turn_on_when_asked": True,
                "created_in_first_turn": True,
            },
        ),
        SandboxedEvalCase(
            name="remote_config_how_do_i",
            prompt=REMOTE_CONFIG_PROMPT,
            followups=[REMOTE_CONFIG_ANSWER],
            setup=seed_existing_user_project,
            expected={**creation, "offers_to_do_it": True, "remote_config_created_safely": True},
        ),
    ]


def _scorers() -> list:
    return [
        FlagCreatedSuccessfully(),
        CreatedInFirstTurn(),
        FlagStateAsExpected(),
        CheckedTheFlag(),
        BlastRadiusBeforeCreate(),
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
        AsksKillSwitchState(),
        RecommendsKillSwitchOn(),
        OffersToDoIt(),
        RemoteConfigCreatedSafely(),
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
