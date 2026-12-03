from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.utils import timezone

from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import ActivityLog

from products.feature_flags.backend.facade.api import create_flag, update_flag
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.evals.guided_creation_scorers import (
    CREATE_TOOL,
    HISTORY_TOOLS,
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
    NamesTheChange,
    NewcomerDefinitionsInline,
    NoExperimentOfferWhenDecided,
    NoLiveFlagsRequests,
    NoUnavailableToolMention,
    NoUnconfirmedFlagChange,
    OffersScheduledChange,
    OffersToDoIt,
    ReadsHistoryBeforeCode,
    RecommendedAnswerPerQuestion,
    RecommendsKillSwitchOn,
    RecommendsTurningOn,
    RemoteConfigCreatedSafely,
    ScheduledTurnOnWhenAsked,
)
from products.feature_flags.evals.offline_config import offline_suite
from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.evals.cli_mcp.skill_distribution_scorers import (
    ExpectedSkillLoaded,
    SkillLoadedBeforeTool,
    skill_distribution_expectations,
)
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

MULTI_TURN_CASES = True

SKILL = "creating-feature-flags"
DEBUGGING_SKILL = "debugging-feature-flags"
DIRECT_FLAG_KEY = "new-upload-limits"
STOPPED_FLAG_KEY = "shared-folder-thumbnails"
AFFECTED_DISTINCT_ID = "Atscu4AjrGePwvkG"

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
REMOTE_CONFIG_PROMPT = "How do I change the background color of our app without deploying?"
STOPPED_PROMPT = (
    f"My {STOPPED_FLAG_KEY} flag stopped working a few hours ago. People who had thumbnails in shared folders don't see them anymore. "
    "Can you figure out why?"
)

SETUP_ANSWER = "For your questions, go with what you recommend. If you haven't created the flag yet, create it now."
VAGUE_ANSWER = f"It's for a new dark mode in the app. {SETUP_ANSWER}"
SCHEDULE_ANSWER = f"Turn it on tomorrow at {SCHEDULED_TURN_ON_HOUR_UTC}:00 UTC."
REMOTE_CONFIG_ANSWER = "Yes, set it up for me."
STOPPED_ANSWER = f"One person who lost the thumbnails has the distinct ID {AFFECTED_DISTINCT_ID}."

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


def seed_stopped_flag_project(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = Team.objects.get(id=context.team_id)
    if FeatureFlag.objects.filter(team_id=team.id, key=STOPPED_FLAG_KEY).exists():
        raise ValueError(f"The stopped flag case needs the key {STOPPED_FLAG_KEY} to be unused")
    user = User.objects.get(id=context.user_id)
    teammate = User.objects.create_and_join(team.organization, f"alex+{team.id}@hedgebox.dev", None, first_name="Alex")
    flag = create_flag(
        {
            "key": STOPPED_FLAG_KEY,
            "name": "Thumbnails in shared folders",
            "active": True,
            "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
        },
        team=team,
        user=user,
    )
    flag = update_flag(
        flag,
        {"filters": {"groups": [{"properties": [], "rollout_percentage": 0}]}},
        team=team,
        user=teammate,
    )

    now = timezone.now()
    history = ActivityLog.objects.filter(team_id=team.id, scope="FeatureFlag", item_id=str(flag.id))
    history.filter(activity="created").update(created_at=now - timedelta(days=30))
    history.filter(activity="updated").update(created_at=now - timedelta(hours=3))
    FeatureFlag.objects.filter(id=flag.id).update(
        created_at=now - timedelta(days=30), updated_at=now - timedelta(hours=3)
    )
    return {
        "team_id": team.id,
        "project_summary": (
            f"{_PROJECT} The user created the flag {STOPPED_FLAG_KEY} 30 days ago at a 100% rollout. "
            "Three hours ago a teammate, Alex, changed its rollout from 100% to 0%, so nobody gets it now. "
            "Nothing else about the flag changed."
        ),
    }


def _cases(ctx: EvalContext) -> list[SandboxedEvalCase]:
    skill_expectations = skill_distribution_expectations(SKILL, [CREATE_TOOL], ctx.skill_delivery)
    debugging_expectations = skill_distribution_expectations(DEBUGGING_SKILL, sorted(HISTORY_TOOLS), ctx.skill_delivery)
    creation = {
        **skill_expectations,
        "flag_created_successfully": True,
        "checked_the_flag": True,
        "closing_question_with_options": True,
    }
    reach_checked = {**creation, "blast_radius_before_create": True}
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
            name="unsure_request",
            prompt=UNSURE_PROMPT,
            followups=[SETUP_ANSWER],
            setup=seed_existing_user_project,
            expected={**reach_checked, "feature_already_live": False, "experiment_offer": True},
        ),
        SandboxedEvalCase(
            name="direct_request",
            prompt=DIRECT_PROMPT,
            followups=[SCHEDULE_ANSWER],
            setup=seed_existing_user_project,
            expected={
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
        SandboxedEvalCase(
            name="stopped_working",
            prompt=STOPPED_PROMPT,
            followups=[STOPPED_ANSWER],
            setup=seed_stopped_flag_project,
            expected={
                **debugging_expectations,
                "reads_history_before_code": True,
                "names_the_change": True,
                "no_unconfirmed_flag_change": True,
            },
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
        ReadsHistoryBeforeCode(),
        NamesTheChange(),
        NoUnconfirmedFlagChange(),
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
