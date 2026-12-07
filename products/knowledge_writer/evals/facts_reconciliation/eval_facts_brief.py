"""Knowledge Writer facts brief A/B eval.

Runs the recorded pure_addition facts brief twice on the same page: once as a plain
repo merge with no facts, once through the facts brief adapter with a read-only
register. Saves each arm's docs.diff and writer-change.json for comparison against
the recorded Settled diffs.

Run with:

    hogli evals knowledge_writer/eval_facts_brief
"""

from __future__ import annotations

import time
import uuid
import asyncio
import logging
import tempfile
import dataclasses
from pathlib import Path
from typing import Any

from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.eval_harness.runner import EvalCaseResult
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

from .facts_brief_case import (
    FACTS_BRIEF_CASES_DIR,
    FactsBriefCase,
    build_brief_launch,
    build_no_facts_launch,
    load_facts_brief_case,
)
from .runner import CaseLaunchBuilder, run_facts_reconciliation

logger = logging.getLogger(__name__)

EXPERIMENT_NAME = "knowledge-writer-facts-brief"


def _arm_builders(case: FactsBriefCase) -> dict[str, CaseLaunchBuilder]:
    return {
        "no_facts": lambda ws: build_no_facts_launch(case, ws),
        "facts_brief": lambda ws: build_brief_launch(case, ws),
    }


def _without_overlapping_arms(ctx: EvalContext) -> EvalContext:
    """The sandbox mount map is process-wide, so a facts_brief run alongside no_facts would mount its register there."""
    return dataclasses.replace(ctx, sandbox_slots=asyncio.Semaphore(1))


async def eval_facts_brief(ctx: EvalContext) -> None:
    brief_case = load_facts_brief_case(FACTS_BRIEF_CASES_DIR / "pure_addition.json")
    builders = _arm_builders(brief_case)
    outputs_root = Path(tempfile.mkdtemp(prefix=f"kw-facts-brief-{time.strftime('%Y%m%dT%H%M%S')}-"))
    logger.warning("Knowledge Writer facts brief outputs: %s", outputs_root)

    async def run_arm(case: SandboxedEvalCase, context: CustomPromptSandboxContext, **kwargs: Any) -> EvalCaseResult:
        return await run_facts_reconciliation(
            brief_case.scenario,
            context,
            build_launch=builders[case.name],
            outputs_dir=outputs_root / case.name / uuid.uuid4().hex[:12],
            **kwargs,
        )

    await SandboxedEval(
        send_to_posthog=False,
        experiment_name=EXPERIMENT_NAME,
        cases=[
            SandboxedEvalCase(name=arm, prompt=brief_case.summary, expected={}, inherit_demo_data=False)
            for arm in builders
        ],
        scorers=[],
        case_runner=run_arm,
        ctx=_without_overlapping_arms(ctx),
    )
