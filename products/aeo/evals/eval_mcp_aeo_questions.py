"""AI visibility questions a customer's agent answers through the PostHog MCP.

Each case asks one question in natural language and is scored two ways: the routing scorer checks the
agent reached for the AI visibility tool the question calls for, and the answer judge compares the final
message with an answer key the case seeder computes from the seeded check history right before the agent runs.
"""

from __future__ import annotations

from products.aeo.evals.offline_config import offline_suite
from products.aeo.evals.scorers import AEOAnswerCorrectness
from products.aeo.evals.seeders import (
    COMPETITOR_PROMPT,
    Seeder,
    seed_competitors_ahead,
    seed_competitors_on_prompt,
    seed_never_cited_prompts,
    seed_own_cited_pages,
    seed_top_cited_sites,
    seed_topic_visibility,
    seed_weakest_engine,
)
from products.posthog_ai.eval_harness.base import SandboxedEval
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.evals.cli_mcp.scorers import FirstRelevantTool

# `aeo-prompts-list` and `aeo-prompts-topics-list` are left out: they find a prompt id or a topic name,
# a lookup that comes before the read that answers.
AEO_TOOLS = frozenset(
    {
        "aeo-prompts-overview-get",
        "aeo-prompts-rankings-get",
        "aeo-prompts-stats-get",
        "aeo-prompts-checks-list",
        "aeo-prompts-citations-list",
        "execute-sql",
    }
)


def _case(name: str, prompt: str, tool: str | None, setup: Seeder) -> SandboxedEvalCase:
    return SandboxedEvalCase(
        name=name,
        prompt=prompt,
        setup=setup,
        expected={"first_relevant_tool": {"tool": tool}} if tool else {},
        metadata={"area": "ai_visibility", "tool": tool or "any"},
    )


CASES = [
    _case(
        "topic_visibility_30d",
        "How visible is Hedgebox in AI answers for our backup prompts over the last 30 days?",
        "aeo-prompts-overview-get",
        seed_topic_visibility,
    ),
    _case(
        "weakest_engine_30d",
        "Which AI engine mentions Hedgebox least often over the last 30 days?",
        "aeo-prompts-overview-get",
        seed_weakest_engine,
    ),
    _case(
        "competitors_ahead_30d",
        "Which competitors show up in AI answers more often than Hedgebox over the last 30 days?",
        "aeo-prompts-rankings-get",
        seed_competitors_ahead,
    ),
    # No typed tool splits brand mentions by prompt, so a checks list, an SQL query over the answers or
    # another route can all answer this. Only the answer is scored.
    _case(
        "competitors_on_prompt_30d",
        f"Which competitors beat Hedgebox on the prompt '{COMPETITOR_PROMPT.text}' over the last 30 days?",
        None,
        seed_competitors_on_prompt,
    ),
    # The overview and the rankings both return the cited domains, so either answers this. Only the answer
    # is scored.
    _case(
        "top_cited_sites_30d",
        "Which sites do AI answers cite most often for our prompts over the last 30 days?",
        None,
        seed_top_cited_sites,
    ),
    _case(
        "own_cited_pages_30d",
        "Which Hedgebox pages do AI engines cite most over the last 30 days?",
        "aeo-prompts-rankings-get",
        seed_own_cited_pages,
    ),
    # The overview counts the uncited prompts and `aeo-prompts-list` with `needs_improvement` names them, so
    # either can come first. Only the answer is scored.
    _case(
        "never_cited_prompts_30d",
        "How many of our tracked prompts were never cited by any AI engine in the last 30 days, and which are they?",
        None,
        seed_never_cited_prompts,
    ),
]


async def eval_mcp_aeo_questions(ctx: EvalContext) -> None:
    await SandboxedEval(
        experiment_name="sandboxed-ai-visibility-mcp-questions-cli",
        offline_suite=offline_suite(
            "aeo/eval_mcp_aeo_questions::eval_mcp_aeo_questions",
            metrics=["first_relevant_tool", "aeo_answer_correctness"],
        ),
        cases=CASES,
        scorers=[FirstRelevantTool(relevant_tools=AEO_TOOLS), AEOAnswerCorrectness()],
        ctx=ctx,
        send_to_posthog=True,
    )
