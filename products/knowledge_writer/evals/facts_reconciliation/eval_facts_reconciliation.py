"""Knowledge Writer `facts` reconciliation E2E eval suite.

Runs atomic PostHog `endpoints` reconciliation cases end-to-end against local mounted
git repositories, then grades exported artifacts with zero-trust server `facts verify`,
`facts settle --merged`, `facts settle --closed`, and `publication_check`.

Run with:

    hogli evals knowledge_writer/eval_facts_reconciliation
"""

from __future__ import annotations

from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext

from .fixtures import FIXTURE_VERSION, SCENARIOS_BY_NAME, TOY_SCENARIOS, fixture_fingerprint
from .offline_config import FACTS_RECONCILIATION_SUITE
from .runner import facts_case_runner
from .scorers import FACTS_RECONCILIATION_SCORERS, scenario_expected

EXPERIMENT_NAME = "knowledge-writer-facts-reconciliation"


async def eval_facts_reconciliation(ctx: EvalContext) -> None:
    await SandboxedEval(
        offline_suite=FACTS_RECONCILIATION_SUITE,
        send_to_posthog=True,
        experiment_name=EXPERIMENT_NAME,
        cases=[
            SandboxedEvalCase(
                name=scenario.name,
                # Local summary only; the runner builds the real production writer prompt per case.
                prompt=scenario.evidence,
                expected=scenario_expected(scenario),
                metadata={
                    "mode": scenario.mode,
                    "fixture_version": FIXTURE_VERSION,
                    "fixture_fingerprint": fixture_fingerprint(),
                },
                inherit_demo_data=False,
            )
            for scenario in TOY_SCENARIOS
        ],
        scorers=[scorer() for scorer in FACTS_RECONCILIATION_SCORERS],
        case_runner=facts_case_runner(SCENARIOS_BY_NAME),
        ctx=ctx,
    )
