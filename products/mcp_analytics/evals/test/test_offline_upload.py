import json
import hashlib
import tempfile
import dataclasses
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any, cast

from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase

import httpx
from parameterized import parameterized

from products.mcp_analytics.backend.agent_evals.agent_loop import AgentTrial, ToolCallRecord, TrialUsage
from products.mcp_analytics.backend.agent_evals.grading import GradedReport, TrialGrade, Verdict, scenarios_digest
from products.mcp_analytics.backend.agent_evals.model_graders import GRADERS
from products.mcp_analytics.backend.agent_evals.runner import AgentRunReport
from products.mcp_analytics.backend.agent_evals.scenarios import Scenario
from products.mcp_analytics.evals.offline_upload import SCORERS, UploadFailed, main, upload_graded_run
from products.posthog_ai.eval_harness.test.offline_api import OfflineServer

SCENARIO = Scenario(
    id="flags-list-active",
    intent="List all our active feature flags.",
    success_criteria="Returns the active flags by key.",
    expected_tools=("feature-flag-get-all",),
)
KEY_ENV = "POSTHOG_OFFLINE_EVAL_API_KEY"


def _trial(outcome: str = "answered", error: str | None = None) -> AgentTrial:
    return AgentTrial(
        scenario_id=SCENARIO.id,
        trial=1,
        outcome=outcome,  # type: ignore[arg-type]
        final_text="Two flags.",
        tool_calls=(
            ToolCallRecord(
                name="exec",
                input={"command": "call feature-flag-get-all {}"},
                is_error=False,
                result_text="RESULT-BODY",
                latency_ms=1,
            ),
        ),
        turns=2,
        usage=TrialUsage(),
        duration_ms=3,
        error=error,
    )


def _run(trial: AgentTrial) -> AgentRunReport:
    return AgentRunReport(
        suite="flags", server_origin="http://localhost:8787", header_names=(), tool_names=("exec",),
        scenarios=(SCENARIO,), model="agent-model", effort="low", system_prompt="s", trials_per_scenario=1,
        max_turns=3, max_tokens=10, started_at="2026-01-01T00:00:00+00:00", finished_at="2026-01-01T00:01:00+00:00",
        trials=(trial,),
    )  # fmt: skip


def _graded(run: AgentRunReport, *verdicts: Verdict) -> GradedReport:
    trial = run.trials[0]
    return GradedReport(
        server_origin=run.server_origin,
        model=run.model,
        effort=run.effort,
        trials_per_scenario=run.trials_per_scenario,
        max_turns=run.max_turns,
        max_tokens=run.max_tokens,
        started_at=run.started_at,
        tool_names=run.tool_names,
        scenarios_digest=scenarios_digest(run.scenarios),
        run_digest=hashlib.sha256(run.to_json().encode()).hexdigest(),
        grader_models={verdict.grader: "grader-model" for verdict in verdicts},
        grades=(
            TrialGrade(scenario_id=trial.scenario_id, trial=trial.trial, outcome=trial.outcome, verdicts=verdicts),
        ),
    )


def _fake_api(server: OfflineServer) -> Any:
    return patch("httpx.AsyncClient", new=partial(httpx.AsyncClient, transport=httpx.MockTransport(server.respond)))


def _upload(run: AgentRunReport, report: GradedReport) -> OfflineServer:
    server = OfflineServer()
    with patch.dict("os.environ", {KEY_ENV: "test-only-token"}, clear=True), _fake_api(server):
        upload_graded_run(run, report)
    return server


def _stored_results(server: OfflineServer) -> dict[str, dict[str, Any]]:
    graders = {str(scorer.version): grader for grader, scorer in SCORERS.items()}
    return {graders[version]: cast(dict[str, Any], result) for (_, version), result in server.results.items()}


class TestUploadGradedRun(SimpleTestCase):
    def test_every_grader_has_a_scorer_to_report_to(self) -> None:
        self.assertEqual(set(GRADERS), set(SCORERS))

    @parameterized.expand(
        [
            (
                "a_pass_is_a_true_score_with_the_rationale",
                _trial(),
                Verdict(grader="judge", passed=True, score=1.0, rationale="meets the criteria", model="judge-v1"),
                {"status": "ok", "value": True},
                {"reasoning": "meets the criteria", "metadata": {"score": 1.0, "grader_model": "judge-v1"}},
            ),
            (
                "a_fail_is_a_false_score",
                _trial(),
                Verdict(grader="tool_errors", passed=False, score=0.5, rationale="1 of 2 tool calls errored"),
                {"status": "ok", "value": False},
                {"reasoning": "1 of 2 tool calls errored", "metadata": {"score": 0.5}},
            ),
            (
                "nothing_to_grade_stays_out_of_the_pass_rate",
                _trial(),
                Verdict(grader="expected_tools", passed=None, score=None, rationale="scenario lists no expected tools"),
                {"status": "not_applicable"},
                {"reasoning": "scenario lists no expected tools"},
            ),
            (
                "a_crashed_grader_is_an_error_not_a_fail",
                _trial(),
                Verdict(
                    grader="jev",
                    passed=None,
                    score=None,
                    rationale="grader failed",
                    error="InvalidHeader: Bearer CANARY",
                ),
                {"status": "error", "error_code": "grader_failed"},
                {"error_message": "grader failed"},
            ),
            (
                "an_unreachable_server_is_an_error_not_a_fail",
                _trial(outcome="mcp_error", error="rejected token CANARY"),
                Verdict(grader="judge", passed=None, score=None, rationale="mcp_error: infrastructure failure"),
                {"status": "error", "error_code": "task_error"},
                {"error_message": "mcp_error"},
            ),
            (
                "a_failed_model_call_is_an_error_not_a_fail",
                _trial(outcome="model_error", error="overloaded CANARY"),
                Verdict(grader="judge", passed=None, score=None, rationale="model_error: infrastructure failure"),
                {"status": "error", "error_code": "task_error"},
                {"error_message": "model_error"},
            ),
        ]
    )
    def test_each_verdict_becomes_one_scorer_result(
        self,
        _name: str,
        trial: AgentTrial,
        verdict: Verdict,
        expected: dict[str, Any],
        expected_payload: dict[str, Any],
    ) -> None:
        run = _run(trial)

        result = _stored_results(_upload(run, _graded(run, verdict)))[verdict.grader]

        payload = result.pop("payload")
        self.assertEqual(expected, {key: result[key] for key in expected})
        self.assertEqual(expected_payload, {key: payload[key] for key in expected_payload})

    def test_the_experiment_names_the_suite_the_server_and_the_scenario_revision(self) -> None:
        run = _run(_trial())
        report = _graded(
            run,
            Verdict(grader="judge", passed=True, score=1.0, rationale="ok"),
            Verdict(grader="tool_errors", passed=True, score=1.0, rationale="ok"),
        )

        server = _upload(run, report)

        expected = {
            "suite_key": "mcp_analytics/agent_evals::flags",
            "application_version": "http://localhost:8787",
            "model_version": "agent-model",
            "dataset_revision_identifier": scenarios_digest((SCENARIO,)),
            "started_at": "2026-01-01T00:00:00+00:00",
            "expected_item_count": 1,
            "expected_result_count": 2,
        }
        self.assertEqual(expected, {key: server.experiment[key] for key in expected})
        self.assertEqual("completed", server.status)
        self.assertEqual(["team:mcp-analytics", "component:mcp/agent-evals"], server.tags)

    def test_the_item_carries_the_task_and_the_answer_without_tool_results(self) -> None:
        run = _run(_trial())

        server = _upload(run, _graded(run, Verdict(grader="judge", passed=True, score=1.0, rationale="ok")))

        (item,) = cast(list[dict[str, Any]], list(server.items.values()))
        self.assertEqual(
            {"case_key": "flags-list-active", "trial": "1"},
            {key: item[key] for key in ("case_key", "trial")},
        )
        payload = item["payload"]
        self.assertEqual("List all our active feature flags.", payload["input"]["intent"])
        self.assertEqual("Two flags.", payload["output"]["answer"])
        self.assertEqual("Returns the active flags by key.", payload["expected_output"]["success_criteria"])
        self.assertEqual(
            [{"name": "exec", "input": {"command": "call feature-flag-get-all {}"}, "is_error": False}],
            payload["output"]["tool_calls"],
        )
        self.assertNotIn("RESULT-BODY", json.dumps(item))

    def test_a_server_failure_text_is_not_uploaded(self) -> None:
        run = _run(_trial(outcome="mcp_error", error="rejected token CANARY"))
        verdict = Verdict(grader="judge", passed=None, score=None, rationale="mcp_error: infrastructure failure")

        server = _upload(run, _graded(run, verdict))

        self.assertNotIn(b"CANARY", b"".join(request.content for request in server.requests))

    @parameterized.expand(
        [
            ("a_start_time_that_is_not_a_time", {"started_at": "yesterday"}),
            ("a_start_time_without_a_timezone", {"started_at": "2026-01-01T00:00:00"}),
            ("a_suite_name_longer_than_an_identifier", {"suite": "s" * 256}),
        ]
    )
    def test_a_report_an_experiment_cannot_hold_fails_as_an_upload(self, _name: str, changed: dict[str, Any]) -> None:
        run = dataclasses.replace(_run(_trial()), **changed)
        report = _graded(run, Verdict(grader="judge", passed=True, score=1.0, rationale="ok"))

        with patch.dict("os.environ", {KEY_ENV: "test-only-token"}, clear=True), _fake_api(OfflineServer()):
            with self.assertRaises(UploadFailed):
                upload_graded_run(run, report)

    def test_without_a_key_nothing_is_sent(self) -> None:
        run = _run(_trial())
        server = OfflineServer()

        with patch.dict("os.environ", clear=True), _fake_api(server):
            url = upload_graded_run(run, _graded(run, Verdict(grader="judge", passed=True, score=1.0, rationale="ok")))

        self.assertIsNone(url)
        self.assertEqual([], server.requests)

    def test_a_rejected_upload_raises_and_does_not_complete_the_experiment(self) -> None:
        run = _run(_trial())
        server = OfflineServer()

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/upload/"):
                return httpx.Response(403, json={"code": "permission_denied"})
            return server.respond(request)

        transport = httpx.MockTransport(respond)
        with (
            patch.dict("os.environ", {KEY_ENV: "test-only-token"}, clear=True),
            patch("httpx.AsyncClient", new=partial(httpx.AsyncClient, transport=transport)),
            self.assertRaises(UploadFailed),
        ):
            upload_graded_run(run, _graded(run, Verdict(grader="judge", passed=True, score=1.0, rationale="ok")))

        self.assertEqual("failed", server.status)

    def test_an_upload_whose_tags_are_refused_is_still_an_upload(self) -> None:
        run = _run(_trial())
        server = OfflineServer()
        refused: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.method == "PATCH":
                refused.append(request.url.path)
                return httpx.Response(403, json={"code": "permission_denied"})
            return server.respond(request)

        with (
            patch.dict("os.environ", {KEY_ENV: "test-only-token"}, clear=True),
            patch("httpx.AsyncClient", new=partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))),
        ):
            url = upload_graded_run(run, _graded(run, Verdict(grader="judge", passed=True, score=1.0, rationale="ok")))

        self.assertEqual(1, len(refused))
        self.assertEqual("completed", server.status)
        self.assertIsNotNone(url)


def _reject(request: httpx.Request) -> httpx.Response:
    return httpx.Response(403, json={"code": "permission_denied"})


class TestUploadEntryPoint(SimpleTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.graded = self._saved(_run(_trial()))

    def _saved(self, run: AgentRunReport) -> GradedReport:
        (self.directory / "run.json").write_text(run.to_json())
        return _graded(run, Verdict(grader="tool_errors", passed=True, score=1.0, rationale="ok"))

    def _main(
        self,
        respond: Callable[[httpx.Request], httpx.Response],
        env: dict[str, str],
        graded: GradedReport | None,
        *flags: str,
    ) -> tuple[int, str, str]:
        if graded:
            (self.directory / "graded.json").write_text(json.dumps(graded.to_dict()))
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.dict("os.environ", env, clear=True),
            patch("httpx.AsyncClient", new=partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            paths = ["--report", str(self.directory / "run.json"), "--graded", str(self.directory / "graded.json")]
            code = main([*paths, *flags])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_a_run_graded_by_the_command_is_uploaded_and_linked(self) -> None:
        server = OfflineServer()
        files = {"report": self.directory / "run.json", "out": self.directory / "graded.json"}
        call_command("grade_mcp_evals", graders="tool_errors", stdout=StringIO(), **files)

        code, stdout, _ = self._main(
            server.respond, {KEY_ENV: "test-only-token"}, None, "--server-version", "my-branch"
        )

        self.assertEqual((0, "completed"), (code, server.status))
        self.assertEqual({"tool_errors"}, set(_stored_results(server)))
        self.assertEqual(
            ("flags on my-branch", "my-branch"), (server.experiment["name"], server.experiment["application_version"])
        )
        self.assertIn(f"/project/2/ai-evals/evaluations/offline/experiments/{server.experiment['id']}", stdout)

    @parameterized.expand(
        [
            ("no_key", {}, {}, None, "POSTHOG_OFFLINE_EVAL_API_KEY is not set"),
            ("a_key_the_project_refuses", {KEY_ENV: "test-only-token"}, {}, _reject, "offline_evaluation_ingestion"),
            (
                "a_run_report_edited_since_it_was_graded",
                {KEY_ENV: "test-only-token"},
                {"run_digest": "0" * 64},
                None,
                "Grade it again",
            ),
            (
                "grades_listed_for_other_trials",
                {KEY_ENV: "test-only-token"},
                {"grades": (TrialGrade(scenario_id=SCENARIO.id, trial=2, outcome="answered", verdicts=()),)},
                None,
                "in the run's order",
            ),
        ]
    )
    def test_a_run_that_is_not_uploaded_exits_nonzero_and_says_why(
        self,
        _name: str,
        env: dict[str, str],
        graded_changes: dict[str, Any],
        respond: Callable[[httpx.Request], httpx.Response] | None,
        said: str,
    ) -> None:
        server = OfflineServer()

        code, stdout, stderr = self._main(
            respond or server.respond, env, dataclasses.replace(self.graded, **graded_changes)
        )

        self.assertEqual((1, "", []), (code, stdout, server.requests))
        self.assertIn(said, stderr)

    @parameterized.expand(
        [("refused_by_default", (), 1, 0), ("uploaded_when_allowed", ("--allow-recorded-scenarios",), 0, 1)]
    )
    def test_scenarios_drafted_from_recorded_usage_are_uploaded_only_when_allowed(
        self, _name: str, flags: tuple[str, ...], exit_code: int, experiments: int
    ) -> None:
        recorded = dataclasses.replace(_run(_trial()), scenarios=(SCENARIO.model_copy(update={"source": "recorded"}),))
        server = OfflineServer()

        code, _, stderr = self._main(server.respond, {KEY_ENV: "test-only-token"}, self._saved(recorded), *flags)

        self.assertEqual((exit_code, experiments), (code, int(bool(server.experiment))))
        self.assertEqual(exit_code == 1, "--allow-recorded-scenarios" in stderr)
