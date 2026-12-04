"""Grade a saved ``run_mcp_evals`` report against the scenarios it ran, without running the agents again.

The same trials can be graded again by other graders to compare them. ``judge`` calls its model
through the AI gateway, which ``run_mcp_evals`` says how to reach. ``jev`` sends the request,
the success criteria and the agent's answer to a System One model. On TypeSafe, which is approved
only for experiments that send no customer data, grade runs against synthetic or PostHog-owned
projects. The scenario text is data too, so ``jev`` refuses scenarios drafted from recorded usage.

``python -m products.mcp_analytics.evals.offline_upload`` uploads the graded run to PostHog's
offline experiments.
"""

import json
import asyncio
import hashlib
from pathlib import Path
from typing import cast

from django.core.management.base import BaseCommand, CommandError, CommandParser

from pydantic import TypeAdapter, ValidationError

from posthog.egress.typesafe import JEV_LATEST

from products.mcp_analytics.backend.agent_evals.agent_loop import AgentTrial
from products.mcp_analytics.backend.agent_evals.grading import (
    GradedReport,
    Grader,
    TrialGrade,
    format_grade_summary,
    grade_trial,
    scenarios_digest,
)
from products.mcp_analytics.backend.agent_evals.model_client import add_allow_recorded_prompts
from products.mcp_analytics.backend.agent_evals.model_graders import (
    DEFAULT_GRADERS,
    DEFAULT_JUDGE_MODEL,
    GRADERS,
    GraderSettings,
    GraderUnavailable,
)
from products.mcp_analytics.backend.agent_evals.runner import AgentRunReport
from products.mcp_analytics.backend.agent_evals.scenarios import Scenario


class Command(BaseCommand):
    help = "Grade a saved agent eval report with pluggable graders and write a JSON report."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--report", type=Path, required=True, help="JSON report written by run_mcp_evals.")
        parser.add_argument("--out", type=Path, required=True, help="Where to write the graded JSON report.")
        parser.add_argument(
            "--graders",
            default=",".join(DEFAULT_GRADERS),
            help=f"Comma-separated, from: {', '.join(GRADERS)}. jev runs only when named.",
        )
        parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL)
        parser.add_argument("--concurrency", type=int, default=4)
        add_allow_recorded_prompts(parser)

    def handle(self, *args: object, **options: object) -> None:
        concurrency = cast(int, options["concurrency"])
        if concurrency <= 0:
            raise CommandError("--concurrency must be a positive integer")
        names = [name.strip() for name in cast(str, options["graders"]).split(",") if name.strip()]
        unknown = sorted(set(names) - set(GRADERS))
        if unknown:
            raise CommandError(f"unknown graders: {', '.join(unknown)}")
        report_path, out = cast(Path, options["report"]), cast(Path, options["out"])
        if out.resolve() == report_path.resolve():
            raise CommandError("--out would overwrite the report being graded")

        try:
            saved = report_path.read_bytes()
            run = TypeAdapter(AgentRunReport).validate_json(saved)
        except OSError as unreadable:
            raise CommandError(f"cannot read {report_path}: {unreadable.strerror}") from None
        except ValidationError as invalid:
            raise CommandError(f"{report_path} is not a run_mcp_evals report: {invalid}") from invalid
        scenarios = {scenario.id: scenario for scenario in run.scenarios}
        missing = sorted({trial.scenario_id for trial in run.trials} - set(scenarios))
        if missing:
            raise CommandError(f"report has trials for scenarios it does not record: {', '.join(missing)}")

        _keep_recorded_text_from_jev(names, run)

        judge_model = cast(str, options["judge_model"])
        grader_settings = GraderSettings(
            judge_model=judge_model, allow_recorded_prompts=cast(bool, options["allow_recorded_prompts"])
        )
        graders: dict[str, Grader] = {}
        for name in names:
            try:
                graders[name] = GRADERS[name](grader_settings)
            except GraderUnavailable as unavailable:
                self.stderr.write(f"skipping grader {name}: {unavailable}")
        if not graders:
            raise CommandError("no grader can run")

        models = {
            "expected_tools": "deterministic",
            "tool_errors": "deterministic",
            "judge": judge_model,
            "jev": JEV_LATEST,
        }
        report = GradedReport(
            server_origin=run.server_origin,
            model=run.model,
            effort=run.effort,
            trials_per_scenario=run.trials_per_scenario,
            max_turns=run.max_turns,
            max_tokens=run.max_tokens,
            started_at=run.started_at,
            tool_names=run.tool_names,
            scenarios_digest=scenarios_digest(run.scenarios),
            run_digest=hashlib.sha256(saved).hexdigest(),
            grader_models={name: models[name] for name in graders},
            grades=asyncio.run(_grade_all(run.trials, scenarios, graders, concurrency)),
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report.to_dict(), indent=2))
        self.stdout.write(f"{format_grade_summary(report)}\nwrote {out}")


async def _grade_all(
    trials: tuple[AgentTrial, ...], scenarios: dict[str, Scenario], graders: dict[str, Grader], concurrency: int
) -> tuple[TrialGrade, ...]:
    slots = asyncio.Semaphore(concurrency)

    async def bounded(trial: AgentTrial) -> TrialGrade:
        async with slots:
            return await grade_trial(scenarios[trial.scenario_id], trial, graders)

    return tuple(await asyncio.gather(*(bounded(trial) for trial in trials)))


def _keep_recorded_text_from_jev(names: list[str], run: AgentRunReport) -> None:
    recorded = sorted(scenario.id for scenario in run.scenarios if scenario.source == "recorded")
    if "jev" in names and recorded:
        raise CommandError(
            f"jev cannot grade {', '.join(recorded)}: scenarios drafted from recorded usage can quote "
            "a customer, and TypeSafe may receive no customer data"
        )
