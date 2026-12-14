from __future__ import annotations

from functools import partial

from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext

from .world_catalog import WORLDS
from .world_runner import run_world_scout
from .world_scorers import ExpectedAction, NoDuplicateReport, NoFalseAlarm, PlantedFindingRecall
from .world_seeders import seed_world
from .world_synthesizer import PROJECT_OBJECT_FINDINGS


async def eval_scout_worlds(ctx: EvalContext) -> None:
    if ctx.skill_delivery != "bundled":
        raise ValueError("Scout evals use the production bundled skill configuration")
    await SandboxedEval(
        send_to_posthog=False,
        experiment_name="scout-worlds-general",
        cases=[
            SandboxedEvalCase(
                name=spec.name,
                prompt="Run the production general scout.",
                setup=partial(seed_world, spec=spec),
                expected={"finding": None if spec.quiet else spec.finding, "inbox": spec.inbox},
            )
            for spec in WORLDS
            # The seeder installs events, the inbox and the scratchpad. It does not create flags or sources yet.
            # The team it seeds into is a copy of the Hedgebox demo project, so only that pack's worlds fit it.
            if spec.finding not in PROJECT_OBJECT_FINDINGS and spec.pack == "workflow_app"
        ],
        scorers=[ExpectedAction(), PlantedFindingRecall(), NoDuplicateReport(), NoFalseAlarm()],
        case_runner=run_world_scout,
        ctx=ctx,
    )
