"""Publish a graded agent eval run to PostHog's offline experiments.

One graded run becomes one experiment: an item per trial, and one scorer result per grader verdict.
Runs of the same scenario file share a suite key, so the scorer history of a suite puts a baseline
and a candidate server next to each other.

Run it on the two reports of one run, with ``POSTHOG_OFFLINE_EVAL_API_KEY`` set::

    python -m products.mcp_analytics.evals.offline_upload --report run.json --graded graded.json

The upload sends each scenario's request, the agent's answer and its tool call inputs to project 2.
The answer and the inputs can repeat what the server returned, so leave a run out when the server's
data may not go there. A scenario drafted from recorded usage can quote whoever was recorded, so
a run of such scenarios is refused unless ``--allow-recorded-scenarios`` is passed.
"""

import sys
import asyncio
import hashlib
import dataclasses
from argparse import ArgumentParser
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError

from products.mcp_analytics.backend.agent_evals.agent_loop import INFRASTRUCTURE_FAILURES, AgentTrial
from products.mcp_analytics.backend.agent_evals.grading import GradedReport, TrialGrade, Verdict
from products.mcp_analytics.backend.agent_evals.runner import AgentRunReport
from products.mcp_analytics.backend.agent_evals.scenarios import Scenario
from products.posthog_ai.eval_harness.engines.types import CaseResult, EvalSummary, ExperimentResult, ScorerResult
from products.posthog_ai.eval_harness.offline_results import (
    OfflineEvalPublisher,
    OfflineEvalSettings,
    OfflineEvalSuite,
    OfflineScorer,
    OfflineUploadError,
)

# One scorer per grader, registered in project 2. A version is immutable there, so a grader that
# changes what passing means needs a new version here.
SCORERS: dict[str, OfflineScorer] = {
    "expected_tools": OfflineScorer(kind="boolean", version=UUID("01a238aa-f843-734f-9f7d-e7b6d0a51d60")),
    "tool_errors": OfflineScorer(kind="boolean", version=UUID("01a23848-45fd-7152-abaa-71cba1afee40")),
    "judge": OfflineScorer(kind="boolean", version=UUID("01a23848-3d2b-7ecb-898a-56f6821fe61b")),
    "jev": OfflineScorer(kind="boolean", version=UUID("01a238aa-ff1b-7b13-a262-58d40226d766")),
}


KEY_ENV = "POSTHOG_OFFLINE_EVAL_API_KEY"


class UploadFailed(Exception):
    pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = ArgumentParser(prog="python -m products.mcp_analytics.evals.offline_upload", description=__doc__)
    parser.add_argument("--report", type=Path, required=True, help="JSON report written by run_mcp_evals.")
    parser.add_argument("--graded", type=Path, required=True, help="What grade_mcp_evals wrote for that report.")
    parser.add_argument(
        "--allow-recorded-scenarios",
        action="store_true",
        help="Upload scenarios drafted from recorded usage. "
        "Pass it only when that usage was recorded in the project the upload goes to.",
    )
    parser.add_argument(
        "--server-version",
        help="What to call the server under test, such as a branch or a commit. Defaults to its origin, "
        "which cannot tell two builds served from the same address apart.",
    )
    options = parser.parse_args(argv)
    try:
        run, run_digest = _read(AgentRunReport, options.report)
        report, _ = _read(GradedReport, options.graded)
        if report.run_digest != run_digest:
            raise UploadFailed(f"{options.graded} does not grade {options.report} as it is now. Grade it again.")
        url = upload_graded_run(
            run,
            report,
            allow_recorded_scenarios=options.allow_recorded_scenarios,
            server_version=options.server_version,
        )
    except UploadFailed as failed:
        sys.stderr.write(f"not uploaded: {failed}\n")
        return 1
    if url is None:
        sys.stderr.write(f"not uploaded: {KEY_ENV} is not set\n")
        return 1
    sys.stdout.write(f"uploaded: {url}\n")
    return 0


def _read[Report](kind: type[Report], path: Path) -> tuple[Report, str]:
    try:
        saved = path.read_bytes()
        return TypeAdapter(kind).validate_json(saved), hashlib.sha256(saved).hexdigest()
    except OSError as unreadable:
        raise UploadFailed(f"cannot read {path}: {unreadable.strerror}") from None
    except ValidationError as invalid:
        raise UploadFailed(f"{path} is not a {kind.__name__}: {invalid.error_count()} invalid fields") from None


def upload_graded_run(
    run: AgentRunReport,
    report: GradedReport,
    *,
    allow_recorded_scenarios: bool = False,
    server_version: str | None = None,
) -> str | None:
    """Return the experiment's URL, or None when no upload key is configured."""
    recorded = sorted(scenario.id for scenario in run.scenarios if scenario.source == "recorded")
    if recorded and not allow_recorded_scenarios:
        raise UploadFailed(
            f"scenarios drafted from recorded usage: {', '.join(recorded)}. Pass --allow-recorded-scenarios "
            "when that usage was recorded in the project the upload goes to."
        )
    graded = [(grade.scenario_id, grade.trial, grade.outcome) for grade in report.grades]
    if graded != [(trial.scenario_id, trial.trial, trial.outcome) for trial in run.trials]:
        raise UploadFailed("the graded report does not list the run's trials in the run's order. Grade it again.")
    try:
        return _upload(run, report, server_version or run.server_origin)
    except (OfflineUploadError, ValueError) as rejected:
        # ValueError: the report holds something an experiment cannot, such as a start time with no timezone.
        raise UploadFailed(str(rejected)) from None


def _upload(run: AgentRunReport, report: GradedReport, server_version: str) -> str | None:
    suite = _suite(run, report, server_version)
    settings = OfflineEvalSettings.from_env(suite)
    if settings is None:
        return None
    publisher = OfflineEvalPublisher(settings, suite)
    name = f"{run.suite} on {server_version}"
    scenarios = {scenario.id: scenario for scenario in run.scenarios}
    upload = publisher.prepare(
        experiment_id=str(uuid4()),
        experiment_name=name,
        started_at=datetime.fromisoformat(run.started_at),
        result=ExperimentResult(
            summary=EvalSummary(engine_name="mcp_agent_evals", experiment_name=name, scores={}),
            results=[
                _case(scenarios[trial.scenario_id], trial, grade)
                for trial, grade in zip(run.trials, report.grades, strict=True)
            ],
        ),
        metadata={
            "agent_model": run.model,
            "effort": run.effort,
            "trials": run.trials_per_scenario,
            "tool_names": list(run.tool_names),
            "grader_models": report.grader_models,
        },
    )

    async def publish() -> str:
        url = await publisher.publish(upload)
        await publisher.tag(upload)
        return url

    # No deadline over the whole upload: each request has its own, and cancelling between them
    # would leave an experiment that is neither complete nor failed.
    return asyncio.run(publish())


def _suite(run: AgentRunReport, report: GradedReport, server_version: str) -> OfflineEvalSuite:
    suite = OfflineEvalSuite.from_scorers(
        key=f"mcp_analytics/agent_evals::{run.suite}",
        project_id=2,
        scorers={grader: SCORERS[grader] for grader in report.grader_models},
        tags=("team:mcp-analytics", "component:mcp/agent-evals"),
    )
    return dataclasses.replace(
        suite,
        experiment_options={
            # The server is what an eval compares, so it is the version under test.
            "application_version": server_version,
            "dataset_source": "local",
            "dataset_revision_identifier": report.scenarios_digest,
        },
    )


def _case(scenario: Scenario, trial: AgentTrial, grade: TrialGrade) -> CaseResult:
    return CaseResult(
        input={"name": scenario.id, "intent": scenario.intent},
        output={
            "answer": trial.final_text,
            "outcome": trial.outcome,
            # Tool results stay out, because one result can be larger than an item may be.
            "tool_calls": [
                {"name": call.name, "input": call.input, "is_error": call.is_error} for call in trial.tool_calls
            ],
        },
        expected={"success_criteria": scenario.success_criteria, "expected_tools": list(scenario.expected_tools)},
        scores={},
        scorer_results={verdict.grader: _scorer_result(verdict) for verdict in grade.verdicts},
        metadata={"turns": trial.turns, "duration_ms": trial.duration_ms, "usage": dataclasses.asdict(trial.usage)},
        # The failure text stays in the local report, because a server can quote a credential back in it.
        error=trial.outcome if trial.outcome in INFRASTRUCTURE_FAILURES else None,
        trial_index=trial.trial,
    )


def _scorer_result(verdict: Verdict) -> ScorerResult:
    if verdict.error:
        # The exception text stays in the local report, because a grader's HTTP client can quote its credential in it.
        return ScorerResult(status="error", error_code="grader_failed", error_message=verdict.rationale)
    if verdict.passed is None:
        return ScorerResult(status="not_applicable", reasoning=verdict.rationale)
    details = {"score": verdict.score, "grader_model": verdict.model}
    return ScorerResult(
        status="ok",
        value=verdict.passed,
        reasoning=verdict.rationale,
        metadata={key: value for key, value in details.items() if value is not None},
    )


if __name__ == "__main__":
    sys.exit(main())
