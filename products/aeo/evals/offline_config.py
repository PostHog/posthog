from collections.abc import Sequence
from uuid import UUID

from products.posthog_ai.eval_harness.harness.requirements import SuiteKind
from products.posthog_ai.eval_harness.offline_results import OfflineEvalSuite, OfflineScorer

_SCORERS: dict[str, OfflineScorer] = {
    "exit_code_zero": OfflineScorer(kind="boolean", version=UUID("01a220b6-4b94-760b-9b14-9aa9c89d91e5")),
    "first_relevant_tool": OfflineScorer(kind="boolean", version=UUID("01a220b6-4b94-760b-9b14-9aaae06ed255")),
    "aeo_answer_correctness": OfflineScorer(kind="numeric", version=UUID("01a220b6-4b94-760b-9b14-9aabaeecb2a5")),
}


def offline_suite(key: str, *, metrics: Sequence[str], suite_kind: SuiteKind = SuiteKind.SANDBOXED) -> OfflineEvalSuite:
    enrolled_metrics = ("exit_code_zero", *metrics) if suite_kind == SuiteKind.SANDBOXED else metrics
    return OfflineEvalSuite.from_scorers(
        key=key,
        project_id=2,
        scorers={metric: _SCORERS[metric] for metric in enrolled_metrics},
        tags=("team:analytics", "component:ai-visibility"),
    )
