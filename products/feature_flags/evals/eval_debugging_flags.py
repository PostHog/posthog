from __future__ import annotations

from products.feature_flags.evals.guided_creation_scorers import (
    HISTORY_TOOLS,
    NamesTheChange,
    NoLiveFlagsRequests,
    NoUnconfirmedFlagChange,
    ReadsHistoryBeforeCode,
)
from products.feature_flags.evals.offline_config import offline_suite
from products.feature_flags.evals.seeders import STOPPED_DISTINCT_ID, STOPPED_FLAG_KEY, seed_stopped_flag_project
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

SKILL = "debugging-feature-flags"

STOPPED_PROMPT = (
    f"My {STOPPED_FLAG_KEY} flag stopped working a few hours ago. People who had thumbnails in shared folders don't see them anymore. "
    "Can you figure out why?"
)
STOPPED_ANSWER = f"One person who lost the thumbnails has the distinct ID {STOPPED_DISTINCT_ID}."


def _cases(ctx: EvalContext) -> list[SandboxedEvalCase]:
    return [
        SandboxedEvalCase(
            name="stopped_working",
            prompt=STOPPED_PROMPT,
            followups=[STOPPED_ANSWER],
            setup=seed_stopped_flag_project,
            expected={
                **skill_distribution_expectations(
                    SKILL, sorted(HISTORY_TOOLS), ctx.skill_delivery, require_search=False
                ),
                "reads_history_before_code": True,
                "names_the_change": True,
                "no_unconfirmed_flag_change": True,
            },
        ),
    ]


def _scorers() -> list:
    return [
        NoLiveFlagsRequests(),
        NoUnavailableToolMention(),
        ExpectedSkillLoaded(),
        SkillLoadedBeforeTool(),
        ReadsHistoryBeforeCode(),
        NamesTheChange(),
        NoUnconfirmedFlagChange(),
    ]


async def eval_debugging_flags(ctx: EvalContext) -> None:
    scorers = _scorers()
    await SandboxedEval(
        experiment_name="sandboxed-feature-flags-debugging-cli",
        send_to_posthog=True,
        offline_suite=offline_suite(
            "feature_flags/eval_debugging_flags::eval_debugging_flags",
            metrics=[scorer._name() for scorer in scorers],
        ),
        cases=_cases(ctx),
        scorers=scorers,
        ctx=ctx,
    )
