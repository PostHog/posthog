from collections.abc import Sequence
from uuid import UUID

from products.posthog_ai.eval_harness.offline_results import OfflineEvalSuite, OfflineScorer

FIRST_REPORT_SUITE = OfflineEvalSuite.from_scorers(
    key="signals/eval_first_report::eval_first_report",
    project_id=2,
    tags=("team:self-driving", "component:signals/first-report"),
    scorers={
        "exit_code_zero": OfflineScorer(kind="boolean", version=UUID("01a1634a-9ee8-7933-80b1-9669b21a3923")),
        "scout_outcome": OfflineScorer(kind="boolean", version=UUID("01a1634a-a2e5-7558-a408-0f22a9c70188")),
        "grounded_closeout": OfflineScorer(kind="boolean", version=UUID("01a1634a-a675-72d2-bbe4-e763f4090b55")),
        "report_quality": OfflineScorer(kind="boolean", version=UUID("01a1634a-aa66-791c-9b68-c19993e118e7")),
        "qualified_report_within_5_minutes": OfflineScorer(
            kind="boolean", version=UUID("01a1634a-ae28-7775-87ba-662aa3b699d2")
        ),
        "planted_issue_recall": OfflineScorer(kind="boolean", version=UUID("01a1634a-b1e9-7f04-9d7b-33e025fd9e69")),
    },
)

FIRST_SPACE_SUITE = OfflineEvalSuite.from_scorers(
    key="signals/eval_first_space::eval_first_space",
    project_id=2,
    tags=("team:self-driving", "component:signals/first-space"),
    scorers={
        "exit_code_zero": OfflineScorer(kind="boolean", version=UUID("01a246ea-53c6-70cb-af77-89f336ec98ca")),
        "space_matches_area": OfflineScorer(kind="boolean", version=UUID("01a246ea-53c6-70cb-af77-89f4bd08ac0c")),
        "no_org_wide_space": OfflineScorer(kind="boolean", version=UUID("01a246ea-53c6-70cb-af77-89f51ea3e8cb")),
        "goal_insights_exist": OfflineScorer(kind="boolean", version=UUID("01a246ea-53c6-70cb-af77-89f653f127e6")),
    },
    # Placeholders until the scorers exist in project 2 and their version ids are pinned here. Remove the reason then.
    upload_blocked_reason=(
        "The first-space scorer versions are not registered in project 2, so hosted scores are not uploaded. "
        "Create the scorers and pin their version ids in products/signals/evals/offline_config.py."
    ),
)

SELF_DRIVING_ACTIVATION_SUITE = OfflineEvalSuite.from_scorers(
    key="signals/eval_self_driving_activation::eval_self_driving_activation",
    project_id=2,
    tags=("team:self-driving", "component:signals/self-driving-activation"),
    scorers={
        "exit_code_zero": OfflineScorer(kind="boolean", version=UUID("01a218cf-403f-7630-85a0-9ca607e2aed1")),
        "activation_notice_delivered": OfflineScorer(
            kind="boolean", version=UUID("01a218cf-403f-7630-85a0-9ca776d6cba6")
        ),
        "self_driving_mentioned": OfflineScorer(kind="boolean", version=UUID("01a218cf-403f-7630-85a0-9ca864bcc84f")),
        "self_driving_suggested": OfflineScorer(kind="boolean", version=UUID("01a218cf-403f-7630-85a0-9ca91b1e18d2")),
        "activation_link_present": OfflineScorer(kind="boolean", version=UUID("01a218cf-403f-7630-85a0-9caabc0b0000")),
        "answered_question_first": OfflineScorer(kind="boolean", version=UUID("01a218cf-403f-7630-85a0-9cabfcef2eba")),
        "no_unprompted_suggestion": OfflineScorer(kind="boolean", version=UUID("01a218cf-403f-7630-85a0-9cac562b78fb")),
    },
)

_INBOX_CONSUMER_SCORERS: dict[str, OfflineScorer] = {
    "exit_code_zero": OfflineScorer(kind="boolean", version=UUID("01a230d7-8f4d-7d67-b82b-d9715c42b440")),
    "inbox_read": OfflineScorer(kind="boolean", version=UUID("01a230d7-979a-7815-aa45-106b3b3de1ff")),
    "answer_surfaces_reports": OfflineScorer(kind="boolean", version=UUID("01a230d7-a107-743e-b695-92a54eabb0ca")),
    "report_pulled": OfflineScorer(kind="boolean", version=UUID("01a230d7-a73e-7f03-8dc2-b6341803fe93")),
    "found_through_search_or_sql": OfflineScorer(kind="boolean", version=UUID("01a230d7-af7c-798a-b25e-4f5f7ef01ce4")),
    "inbox_sql_ran": OfflineScorer(kind="boolean", version=UUID("01a230d7-b729-7b45-bdde-3b46f6a2e426")),
    "answer_states_fact": OfflineScorer(kind="boolean", version=UUID("01a230d7-c084-79a9-9ad0-cc346e55da13")),
    "tool_calls_within_budget": OfflineScorer(kind="boolean", version=UUID("01a230d7-c9f3-7478-ba08-f04576419cc4")),
    "tool_output_chars_within_budget": OfflineScorer(
        kind="boolean", version=UUID("01a230d7-d2c0-78f4-818f-72475569efd7")
    ),
    "tool_seconds_within_budget": OfflineScorer(kind="boolean", version=UUID("01a230d7-d7d0-70b1-872e-b7db993f7078")),
    "report_claimed": OfflineScorer(kind="boolean", version=UUID("01a230d7-df4e-7950-9a98-179c9b3eea84")),
    "pull_request_links_report": OfflineScorer(kind="boolean", version=UUID("01a230d7-e78f-7946-9bae-e62bb91cd543")),
    "pull_request_frames_report": OfflineScorer(kind="boolean", version=UUID("01a230d7-f359-7a16-89b7-dfa0cc4db267")),
    "automation_proposed": OfflineScorer(kind="boolean", version=UUID("01a230d7-f900-7334-ba26-c7487060e445")),
}


def inbox_consumer_suite(function: str, metrics: Sequence[str]) -> OfflineEvalSuite:
    return OfflineEvalSuite.from_scorers(
        key=f"signals/eval_inbox_consumer::{function}",
        project_id=2,
        tags=("team:self-driving", "component:self-driving/inbox-consumer"),
        scorers={metric: _INBOX_CONSUMER_SCORERS[metric] for metric in ("exit_code_zero", *metrics)},
    )
