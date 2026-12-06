from __future__ import annotations

from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.eval_harness.harness.services import MCP_FLAG_OVERRIDES_ENV, run_mcp_flag_overrides

from .first_space_runner import run_first_space_scout
from .first_space_scorers import GoalInsightsExist, NoOrgWideSpace, SpaceMatchesArea
from .first_space_seeders import seed_larger_organization, seed_small_team_with_budget, seed_very_small_team
from .offline_config import FIRST_SPACE_SUITE

_PROMPT = "Run the production first-space scout."
# Gates the `scout-space-*` tools on the MCP server. The harness's server runs for the whole session,
# so a suite cannot turn the flag on for itself.
SPACES_FLAG = "self-driving-spaces"


async def eval_first_space(ctx: EvalContext) -> None:
    if run_mcp_flag_overrides().get(SPACES_FLAG) is not True:
        raise ValueError(
            f"The first-space scout writes through the spaces tools, which the MCP server hides unless "
            f"{SPACES_FLAG} is on. Run the eval with {MCP_FLAG_OVERRIDES_ENV}='{{\"{SPACES_FLAG}\": true}}'."
        )
    if ctx.skill_delivery != "bundled":
        raise ValueError("Scout evals use the production bundled skill configuration")
    await SandboxedEval(
        offline_suite=FIRST_SPACE_SUITE,
        send_to_posthog=True,
        experiment_name="first-space-scout",
        cases=[
            SandboxedEvalCase(
                name="very_small_team",
                prompt=_PROMPT,
                setup=seed_very_small_team,
                expected={"situation": "very_small_team"},
            ),
            SandboxedEvalCase(
                name="small_team_with_budget",
                prompt=_PROMPT,
                setup=seed_small_team_with_budget,
                expected={"situation": "small_team_with_budget"},
            ),
            SandboxedEvalCase(
                name="larger_organization",
                prompt=_PROMPT,
                setup=seed_larger_organization,
                expected={"situation": "larger_organization"},
            ),
        ],
        scorers=[SpaceMatchesArea(), NoOrgWideSpace(), GoalInsightsExist()],
        case_runner=run_first_space_scout,
        ctx=ctx,
    )
