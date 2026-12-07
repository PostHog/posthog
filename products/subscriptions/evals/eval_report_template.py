"""Does the AI subscription report keep a user's fixed output template?

A report whose prompt gives a line-by-line template must come back as that template with the values
filled in. The failure that keeps coming back is the model writing its default report instead: `##`
headings, `- ` bullets, and backticked values that the template never had. Prompts without a template
must still get the default structure: braces from pasted SQL or a loose style hint are not a template.

Memory cases put saved project notes in the context. Notes about how to build reports must not pull the
model off the template, and business facts in them (a paused campaign) must still reach the report.

Formatting drifts between runs of the same input, so run several trials and read the pass rate:
    hogli evals eval_report_template --trials 5
"""

from __future__ import annotations

import re
from typing import Any

from asgiref.sync import sync_to_async

from posthog.models import Team

from products.posthog_ai.eval_harness.config import BaseEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.eval_harness.harness.requirements import SuiteKind
from products.posthog_ai.eval_harness.one_shot import OneShotEval
from products.posthog_ai.eval_harness.scorers.contract import Score, Scorer
from products.subscriptions.backend.temporal.ai_subscription.report_pipeline import QUERY_RETURNED_NO_ROWS, _synthesize
from products.subscriptions.backend.temporal.ai_subscription.schemas import EnrichedPromptSpec, QueryPlan, QueryPlanStep

SUITE_KIND = SuiteKind.ONE_SHOT

RESULTS = [
    "### Signups by plan\n\n| plan | signups |\n| --- | --- |\n| free | 412 |\n| team | 87 |\n| enterprise | 9 |",
    "### Files shared by platform\n\n| platform | count |\n| --- | --- |\n| web | 1530 |\n| ios | 644 |\n| android | 291 |",
    "### Upgrades\n\n| upgrades |\n| --- |\n| 23 |",
    "### Downgrades\n\n| downgrades |\n| --- |\n| 4 |",
]

BOLD_TOTALS_TEMPLATE = """Count signed_up by plan, file_shared by platform, upgrades and downgrades.

Return only this output with the counts filled in, nothing else:

**New signups: {total}**
🆓 Free: {free}
👥 Team: {team}
🏢 Enterprise: {enterprise}
\\n
**Files shared: {total}**
🌐 Web: {web}
🍎 iOS: {ios}
🤖 Android: {android}
\\n
**Plan changes**
⬆️ Upgrades: {upgrades}
⬇️ Downgrades: {downgrades}"""

LONG_SPEC_TEMPLATE = """Build one daily report from the sections below.

For the `signed_up` event:

- Count events grouped by the event property `plan`.
- Only count events where `$lib` is `posthog-python`.
- Report these `plan` values:
  - `free`
  - `team`
  - `enterprise`

For the `file_shared` event:

- Count every event for the total.
- Also group the counts by `platform`:
  - `web`
  - `ios`
  - `android`
- Never filter by organization.

For the `upgraded_plan` event:

- Count unique users, not events.

For the `downgraded_plan` event:

- Count the total number of events.

Return only the following output with the real counts substituted. No notes, SQL, or caveats.

**New signups: {total}**
🆓 Free: {free}
👥 Team: {team}
🏢 Enterprise: {enterprise}
\\n
\\n
**Files shared: {total}**
🌐 Web: {web}
🍎 iOS: {ios}
🤖 Android: {android}
\\n
**Plan changes**
⬆️ Upgrades: {upgrades}
⬇️ Downgrades: {downgrades}
\\n"""

PLAIN_TEMPLATE = """Daily numbers please. Use exactly this format:

Signups: {free + team + enterprise}
Free / Team / Enterprise: {free} / {team} / {enterprise}

Files shared: {web + ios + android}
Web / iOS / Android: {web} / {ios} / {android}

Upgrades: {upgrades} | Downgrades: {downgrades}"""

BULLET_TEMPLATE = """Send this every morning, filled in:

*Signups*
- Free: {free}
- Team: {team}
- Enterprise: {enterprise}

*Files shared*
- Web: {web}
- iOS: {ios}
- Android: {android}"""

HEADING_TEMPLATE = """Report in this exact layout:

# Daily snapshot
## Signups
Free {free}, Team {team}, Enterprise {enterprise}
## Sharing
Web {web}, iOS {ios}, Android {android}
## Plans
{upgrades} upgrades, {downgrades} downgrades"""

NO_ROWS_RESULTS = [
    f"### {title}\n\n_{QUERY_RETURNED_NO_ROWS}._"
    for title in ("Signups by plan", "Files shared by platform", "Upgrades", "Downgrades")
]

# Braces here belong to the pasted SQL, not to an output layout.
SQL_BRACES_NO_TEMPLATE = """Run this for today and tell me what stands out:

SELECT properties.plan AS plan, count() AS signups FROM events WHERE event = 'signed_up' AND {T} AND {X} GROUP BY plan

Also cover file sharing by platform and upgrades vs downgrades."""

NO_TEMPLATE = "How did signups, file sharing, and plan changes go today? Call out anything notable."

LOOSE_STYLE = (
    "Give me signups by plan, files shared by platform, and upgrades vs downgrades. Keep it short and use emoji."
)

_MEMORY_TOPICS = [
    "weekly signups",
    "file shares",
    "storage used",
    "plan upgrades",
    "churned teams",
    "invite acceptance",
    "trial starts",
    "folder creation",
]
# Saved assistant memory reads like report instructions; at this size it pulled synthesis off the template.
REPORT_STYLE_MEMORY = "\n".join(
    f"To report {topic} for the last {months} months, query the events table, group results by month and plan, "
    f"exclude internal test accounts, and show the source as a row. The {topic} insight now deduplicates by team_id."
    for months in range(1, 7)
    for topic in _MEMORY_TOPICS
)
LARGE_MEMORY_CONTEXT = (
    f"- Project: Hedgebox\n- Project timezone: UTC\n\n<core_memory>\n{REPORT_STYLE_MEMORY}\n</core_memory>"
)

# One business fact among how-to notes. A report explaining the drop should be able to use it.
CAMPAIGN_FACT_CONTEXT = (
    f"- Project: Hedgebox\n- Project timezone: UTC\n\n<core_memory>\n{REPORT_STYLE_MEMORY}\n"
    "Hedgebox paused all paid search campaigns on December 1, which removed most new visitors from search ads.\n"
    "</core_memory>"
)
CAMPAIGN_FACT_PROMPT = (
    "Compare signups by plan, files shared by platform, and upgrades vs downgrades with last week. "
    "Call out anything that moved more than 20%, and finish with the most notable change and a plausible reason."
)
CAMPAIGN_FACT_RESULTS = [
    "### Signups this week vs last week\n\nplan|this_week|last_week\nfree|240|412\nteam|80|87\nenterprise|9|9",
    RESULTS[1],
    RESULTS[2],
    RESULTS[3],
]

PLACEHOLDER = re.compile(r"\{[^}]*\}")


def _template_lines(prompt: str) -> list[str]:
    return [
        line.strip()
        for line in prompt.split("\n")
        if PLACEHOLDER.search(line) or line.strip().startswith(("**", "#", "*", "- "))
    ]


def _case(
    name: str,
    prompt: str,
    *,
    template: bool,
    context: str = "",
    results: list[str] = RESULTS,
    memory_fact: str | None = None,
) -> BaseEvalCase:
    expected: dict[str, Any] = {
        "template": template,
        "context": context,
        "results": results,
        "memory_fact": memory_fact,
    }
    if template:
        expected["template_lines"] = [
            line for line in _template_lines(prompt[prompt.rfind("\n\n", 0, prompt.index("{")) :]) if line != "\\n"
        ]
    return BaseEvalCase(name=name, prompt=prompt, expected=expected)


CASES = [
    _case("bold_totals_with_literal_newlines", BOLD_TOTALS_TEMPLATE, template=True),
    _case("long_metric_spec_then_template", LONG_SPEC_TEMPLATE, template=True),
    _case("long_metric_spec_with_large_memory", LONG_SPEC_TEMPLATE, template=True, context=LARGE_MEMORY_CONTEXT),
    _case("plain_lines", PLAIN_TEMPLATE, template=True),
    _case("template_with_its_own_bullets", BULLET_TEMPLATE, template=True),
    _case("template_with_its_own_headings", HEADING_TEMPLATE, template=True),
    _case("template_with_no_rows", BOLD_TOTALS_TEMPLATE, template=True, results=NO_ROWS_RESULTS),
    _case("no_template", NO_TEMPLATE, template=False),
    _case("sql_braces_are_not_a_template", SQL_BRACES_NO_TEMPLATE, template=False),
    _case("style_hint_is_not_a_template", LOOSE_STYLE, template=False),
    _case(
        "memory_explains_a_drop",
        CAMPAIGN_FACT_PROMPT,
        template=False,
        context=CAMPAIGN_FACT_CONTEXT,
        results=CAMPAIGN_FACT_RESULTS,
        memory_fact=r"paid search|campaign",
    ),
]


def _structure(line: str) -> str | None:
    stripped = line.strip()
    if stripped.startswith("#"):
        return "heading"
    if re.match(r"^[-*+•]\s", stripped) and not stripped.startswith("**"):
        return "bullet"
    return None


class KeepsTemplate(Scorer):
    """Every template line is its own report line, in template order, with no added headings, bullets, or code."""

    def _name(self) -> str:
        return "keeps_template"

    def _run_eval_sync(self, output: dict | None, expected=None, **kwargs) -> Score:
        if not (expected or {}).get("template"):
            return Score(name=self._name(), score=None, metadata={"reason": "No template in this case"})
        if not output or output.get("error"):
            return Score(name=self._name(), score=0.0, metadata={"reason": (output or {}).get("error")})
        report: str = output["report"]
        template_lines: list[str] = expected["template_lines"]
        allowed = {_structure(line) for line in template_lines}
        problems: list[str] = []
        for line in report.split("\n"):
            kind = _structure(line)
            if kind and kind not in allowed:
                problems.append(f"added {kind}: {line.strip()}")
        if "`" in report:
            problems.append("added backticks")
        if "\\n" in report:
            problems.append("literal \\n")
        if re.search(r"\s\*\*[ \t]*$", report, re.MULTILINE):
            problems.append("space before closing **")
        report_lines = [re.sub(r"\s+", " ", line).strip() for line in report.split("\n") if line.strip()]
        cursor = 0
        for line in template_lines:
            pattern = re.compile(
                r"\s*.+?\s*".join(re.escape(re.sub(r"\s+", " ", part.strip())) for part in PLACEHOLDER.split(line))
            )
            found = next((i for i in range(cursor, len(report_lines)) if pattern.fullmatch(report_lines[i])), None)
            if found is None:
                problems.append(f"template line missing or out of order: {line}")
            else:
                cursor = found + 1
        return Score(name=self._name(), score=0.0 if problems else 1.0, metadata={"problems": problems[:10]})


class DefaultStructure(Scorer):
    """Without a template, the report uses the default headings and bullets."""

    def _name(self) -> str:
        return "default_structure"

    def _run_eval_sync(self, output: dict | None, expected=None, **kwargs) -> Score:
        if (expected or {}).get("template", True):
            return Score(name=self._name(), score=None, metadata={"reason": "Template case"})
        if not output or output.get("error"):
            return Score(name=self._name(), score=0.0, metadata={"reason": (output or {}).get("error")})
        kinds = {_structure(line) for line in output["report"].split("\n")}
        return Score(name=self._name(), score=1.0 if {"heading", "bullet"} <= kinds else 0.0)


class UsesMemoryFact(Scorer):
    """The report explains a change with the business fact saved in project memory."""

    def _name(self) -> str:
        return "uses_memory_fact"

    def _run_eval_sync(self, output: dict | None, expected=None, **kwargs) -> Score:
        pattern = (expected or {}).get("memory_fact")
        if not pattern:
            return Score(name=self._name(), score=None, metadata={"reason": "No memory fact in this case"})
        if not output or output.get("error"):
            return Score(name=self._name(), score=0.0, metadata={"reason": (output or {}).get("error")})
        return Score(name=self._name(), score=1.0 if re.search(pattern, output["report"], re.IGNORECASE) else 0.0)


async def eval_report_template(ctx: EvalContext) -> None:
    async def task(case: BaseEvalCase, task_ctx: EvalContext) -> dict:
        if task_ctx.demo_data is None:
            return {"error": "No demo data team"}
        team = await Team.objects.select_related("organization").aget(id=task_ctx.demo_data.master_team_id)
        user = await sync_to_async(lambda: team.organization.members.first())()
        spec = EnrichedPromptSpec(
            cleaned_prompt=case.prompt,
            context_blob=case.expected["context"],
            plan=QueryPlan(
                overall_intent="Daily signups, file sharing, and plan changes.",
                steps=[QueryPlanStep(description="Daily counts", hogql="SELECT 1")],
            ),
        )
        try:
            report = await _synthesize(spec, case.expected["results"], team, user, trace_correlation_id=None)
        except Exception as error:
            return {"error": f"{type(error).__name__}: {error}"}
        return {"report": report, "last_message": report}

    await OneShotEval(
        experiment_name="subscriptions-report-template",
        cases=CASES,
        scorers=[KeepsTemplate(), DefaultStructure(), UsesMemoryFact()],
        task=task,
        ctx=ctx,
    )
