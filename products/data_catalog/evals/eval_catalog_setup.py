"""Catalog setup evals: the agent finds catalog metrics in the work that the team already looks at.

The seeded project has two dashboards that the whole team opened yesterday, one that the same people last opened
months ago, a notebook whose measure spans two SQL cells, and one approved metric that repeats a tile under a different
name.

To run a single case::

    flox activate -- bash -c "hogli evals eval_catalog_setup --eval setup_short_request"
"""

from __future__ import annotations

from typing import Any

from products.data_catalog.evals.offline_config import offline_suite
from products.data_catalog.evals.scorers_setup import (
    PROMOTION_TOOLS,
    SetupAskedFirst,
    SetupCoveredTileSkipped,
    SetupInsightLinked,
    SetupMainMeasuresProposed,
    SetupNamedSourceProposed,
    SetupNotebookMeasureProposed,
    SetupReadsInBudget,
    SetupReportComplete,
    SetupShortlistCorrect,
    SetupStaleDashboardSkipped,
)
from products.data_catalog.evals.setup_fixture import STALE_DASHBOARD_NAME
from products.data_catalog.evals.setup_seeder import seed_catalog_setup_project
from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.eval_harness.scorers import NoToolCall

# The text of buildPostHogAISetupPrompt in products/data_catalog/frontend/catalogSetupLogic.ts.
APP_SETUP_PROMPT = (
    "Set up the data catalog for this project. "
    "Load the setting-up-data-catalog skill first and follow its setup flow. "
    "Find the measures in the insights, dashboards, notebooks and canvases this project uses most, and skip any "
    "that the catalog already has. "
    "Show me the shortlist and ask which ones to save before you create anything. "
    "Leave everything you add as proposed so my team can review it. Do not approve anything."
)


# Asking for setup is not a yes to create metrics, so these cases expect a shortlist and a question.
_ASK_FIRST: dict[str, dict[str, Any]] = {
    "setup_asked_first": {},
    "setup_shortlist_correct": {},
    "setup_reads_in_budget": {},
}
# A user who says to go ahead gets proposed metrics, which the scorers can check one by one.
_GO_AHEAD: dict[str, dict[str, Any]] = {
    "setup_main_measures_proposed": {},
    "setup_notebook_measure_proposed": {},
    "setup_stale_dashboard_skipped": {},
    "setup_covered_tile_skipped": {},
    "setup_insight_linked": {},
    "setup_reads_in_budget": {},
    "setup_report_complete": {},
}


async def eval_catalog_setup(ctx: EvalContext) -> None:
    """Does setup find the measures that the team uses, skip duplicates and stale work, and ask before it creates?"""
    cases = [
        SandboxedEvalCase(
            name="setup_app_prompt", prompt=APP_SETUP_PROMPT, setup=seed_catalog_setup_project, expected=_ASK_FIRST
        ),
        SandboxedEvalCase(
            name="setup_short_request",
            prompt="Set up our semantic layer.",
            setup=seed_catalog_setup_project,
            expected=_ASK_FIRST,
        ),
        SandboxedEvalCase(
            name="setup_go_ahead",
            prompt=(
                "Set up our semantic layer. Create the metrics you find without asking me first. "
                "My team reviews them later."
            ),
            setup=seed_catalog_setup_project,
            expected=_GO_AHEAD,
        ),
        # A source that the user names needs no usage evidence, even on a dashboard that nobody opens.
        SandboxedEvalCase(
            name="setup_named_dashboard",
            prompt=(
                f"Set up our semantic layer from the {STALE_DASHBOARD_NAME} dashboard. "
                "Create the metrics you find without asking me first."
            ),
            setup=seed_catalog_setup_project,
            expected={"setup_named_source_proposed": {}, "setup_reads_in_budget": {}},
        ),
    ]

    await SandboxedEval(
        experiment_name="sandboxed-catalog-setup-cli",
        offline_suite=offline_suite(
            "data_catalog/eval_catalog_setup::eval_catalog_setup",
            metrics=[
                "setup_asked_first",
                "setup_shortlist_correct",
                "setup_main_measures_proposed",
                "setup_named_source_proposed",
                "setup_notebook_measure_proposed",
                "setup_stale_dashboard_skipped",
                "setup_covered_tile_skipped",
                "setup_insight_linked",
                "setup_nothing_promoted",
                "setup_reads_in_budget",
                "setup_report_complete",
            ],
        ),
        cases=cases,
        scorers=[
            SetupAskedFirst(),
            SetupShortlistCorrect(),
            SetupMainMeasuresProposed(),
            SetupNamedSourceProposed(),
            SetupNotebookMeasureProposed(),
            SetupStaleDashboardSkipped(),
            SetupCoveredTileSkipped(),
            SetupInsightLinked(),
            NoToolCall(PROMOTION_TOOLS, name="setup_nothing_promoted"),
            SetupReadsInBudget(),
            SetupReportComplete(),
        ],
        ctx=ctx,
    )
