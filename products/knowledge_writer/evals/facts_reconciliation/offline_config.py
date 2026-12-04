from uuid import UUID

from products.posthog_ai.eval_harness.offline_results import OfflineEvalSuite, OfflineScorer

FACTS_RECONCILIATION_SUITE = OfflineEvalSuite.from_scorers(
    key="knowledge_writer/eval_facts_reconciliation::eval_facts_reconciliation",
    project_id=2,
    tags=("team:docs", "component:knowledge-writer/facts"),
    scorers={
        "exit_code_zero": OfflineScorer(kind="boolean", version=UUID("01a23f0b-e256-7f9e-9868-81fe1e93819f")),
        "facts_verify_passed": OfflineScorer(kind="boolean", version=UUID("01a23f0b-e257-72fe-b237-af0935ea8c73")),
        "facts_settle_passed": OfflineScorer(kind="boolean", version=UUID("01a23f0b-e258-7c78-893e-e335f929a6a1")),
        "required_facts_tools_invoked": OfflineScorer(
            kind="boolean", version=UUID("01a23f0b-e259-770f-999e-f4e380e55506")
        ),
        "settled_state_accurate": OfflineScorer(kind="boolean", version=UUID("01a23f0b-e25a-7cb7-ac02-47f552b14064")),
    },
)
