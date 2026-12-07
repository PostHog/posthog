"""Questions a customer's agent answers with SQL through the PostHog MCP.

The web analytics questions suite asks what the typed web tools answer. These cases ask what agents mostly
answer with ``execute-sql``: a lookup of one user, "people who did X", and questions about the project's own
setup. Three cases have a shape that agent-written SQL often gets rejected for: an aggregate whose natural
alias is the name of the column it reads, a day bucket in a timezone that is not the project's, and a column
alias that is a reserved word. One case names an event loosely, the way a person would.

Each case is scored by the answer judge against an oracle the case seeder computes from the seeded project
right before the agent runs. No case is scored on which tool the agent picked, because a typed tool that
gives the same answer is as good as SQL.
"""

from __future__ import annotations

from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.web_analytics.evals.offline_config import offline_suite
from products.web_analytics.evals.scorers import WebAnswerCorrectness
from products.web_analytics.evals.seeders import (
    DAY_BUCKET_TIMEZONE,
    INSIGHT_NAME_FRAGMENT,
    PLANTED_USER_EMAIL,
    Seeder,
    seed_daily_signups_in_another_timezone,
    seed_first_upload_this_week,
    seed_group_types,
    seed_insights_named_signup,
    seed_plan_change_first_and_last,
    seed_purchases_and_revenue,
    seed_upgraders_by_country,
    seed_uploaders_who_never_shared,
    seed_user_last_active,
    seed_user_recent_events,
)


def _case(name: str, prompt: str, setup: Seeder, shape: str) -> SandboxedEvalCase:
    return SandboxedEvalCase(name=name, prompt=prompt, setup=setup, metadata={"area": "agent_sql", "shape": shape})


CASES = [
    _case(
        "user_last_active",
        f"When was the user {PLANTED_USER_EMAIL} last active, and how many files did they upload in the last 30 days?",
        seed_user_last_active,
        "user_lookup",
    ),
    _case(
        "user_recent_events",
        f"What are the 3 most recent events of the user {PLANTED_USER_EMAIL}, and when did each happen?",
        seed_user_recent_events,
        "user_lookup",
    ),
    _case(
        "uploaders_who_never_shared",
        "How many of the users who uploaded a file in the last 30 days did not share a file link in that time?",
        seed_uploaders_who_never_shared,
        "people_who_did",
    ),
    _case(
        "upgraders_by_country",
        "Which countries are the users who upgraded their plan in the last 30 days in? Give the number of users per country.",
        seed_upgraders_by_country,
        "people_who_did",
    ),
    _case(
        "group_types",
        "Which group types does this project have, and what is the index of each?",
        seed_group_types,
        "project_metadata",
    ),
    _case(
        "insights_named_signup",
        f"Which saved insights have '{INSIGHT_NAME_FRAGMENT}' in their name?",
        seed_insights_named_signup,
        "project_metadata",
    ),
    _case(
        "first_upload_this_week",
        "Take the users who uploaded a file in the last 30 days and each user's first upload in that period. "
        "For how many of them was that first upload in the last 7 days?",
        seed_first_upload_this_week,
        "aggregate_alias",
    ),
    _case(
        "daily_signups_in_another_timezone",
        f"How many sign-ups did we get on each of the last 7 complete days, by calendar day in {DAY_BUCKET_TIMEZONE}?",
        seed_daily_signups_in_another_timezone,
        "timezone_day_bucket",
    ),
    _case(
        "plan_change_first_and_last",
        "For plan upgrades and plan downgrades in the last 30 days: how many times did each happen, and on which "
        "days did each first and last happen?",
        seed_plan_change_first_and_last,
        "reserved_word_alias",
    ),
    _case(
        "purchases_and_revenue",
        "How many purchases were made in the last 30 days, and what was the total revenue?",
        seed_purchases_and_revenue,
        "loose_event_name",
    ),
]


async def eval_mcp_sql_questions(ctx: EvalContext) -> None:
    await SandboxedEval(
        experiment_name="sandboxed-web-analytics-mcp-sql-questions-cli",
        offline_suite=offline_suite(
            "web_analytics/eval_mcp_sql_questions::eval_mcp_sql_questions",
            metrics=["web_answer_correctness"],
        ),
        cases=CASES,
        scorers=[WebAnswerCorrectness()],
        ctx=ctx,
        send_to_posthog=True,
    )
