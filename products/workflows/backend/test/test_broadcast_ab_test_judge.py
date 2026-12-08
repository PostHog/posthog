from datetime import UTC, datetime, timedelta
from typing import Any, cast

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase

import requests
from parameterized import parameterized

from posthog.schema import CachedExperimentQueryResponse

from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.services.batch_run_outcome import BatchRunSendCounts
from products.workflows.backend.services.broadcast_ab_test_judge import (
    ABTestRead,
    read_ab_test,
    sweep_broadcast_ab_tests,
)
from products.workflows.backend.tasks.ab_tests import BROADCAST_SWEEP_LOCK_KEY, sweep_broadcast_ab_tests_task

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
JUDGE = "products.workflows.backend.services.broadcast_ab_test_judge"


def _read(chance: float, guardrail_worse: bool = False) -> ABTestRead:
    return ABTestRead(
        control_samples=200,
        control_rate=0.1,
        test_samples=200,
        test_rate=0.2,
        test_chance_to_win=chance,
        test_worse_on_a_guardrail=guardrail_worse,
    )


class TestBroadcastABTestSweep(BaseTest):
    _switched_off: MagicMock

    def setUp(self) -> None:
        super().setUp()
        self.hog_flow = HogFlow.objects.create(team=self.team, name="Launch", origin_product="broadcasts")
        for target, kwargs in (
            (
                "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation",
                {},
            ),
            (f"{JUDGE}._end_experiment", {}),
            (f"{JUDGE}._switched_off", {"return_value": False}),
        ):
            patcher = patch(target, **cast(dict[str, Any], kwargs))
            setattr(self, target.rsplit(".", 1)[1], patcher.start())
            self.addCleanup(patcher.stop)

    @parameterized.expand(
        [
            ("pilot_still_sending", {}, False, None, {}, None),
            ("pilot_settled", {}, True, None, {"ended": True}, None),
            (
                "pilot_unsettled_for_a_day",
                {"ab_test_pilot_enqueued_at": NOW - timedelta(hours=25)},
                False,
                None,
                {"ended": True},
                None,
            ),
            (
                # The time limit comes before the settlement query, which keeps failing.
                "settlement_query_fails_for_a_day",
                {"ab_test_pilot_enqueued_at": NOW - timedelta(hours=25)},
                None,
                None,
                {"ended": True},
                None,
            ),
            ("tests_off_while_the_pilot_sends", {}, False, None, {"arm": "control", "reason": "tests_off"}, None),
            (
                "tests_off_after_a_verdict",
                {
                    "ab_test_pilot_ended_at": NOW - timedelta(hours=5),
                    "ab_test_decision": {"arm": "test", "decided_at": (NOW - timedelta(minutes=5)).isoformat()},
                },
                True,
                None,
                {"ended": True, "arm": "control", "reason": "tests_off"},
                None,
            ),
            (
                # The release may already hold the test arm, so switching off can't record control for it.
                "tests_off_after_a_release_request",
                {
                    "ab_test_pilot_ended_at": NOW - timedelta(hours=5),
                    "ab_test_decision": {
                        "arm": "test",
                        "decided_at": (NOW - timedelta(minutes=10)).isoformat(),
                        "release_requested_at": (NOW - timedelta(minutes=5)).isoformat(),
                    },
                },
                True,
                None,
                {"ended": True, "arm": "test", "released": True},
                "test",
            ),
            (
                "release_refused_for_a_day",
                {
                    "ab_test_pilot_ended_at": NOW - timedelta(hours=30),
                    "ab_test_decision": {"arm": "test", "decided_at": (NOW - timedelta(hours=25)).isoformat()},
                },
                True,
                None,
                {"ended": True, "arm": "test", "status": "failed"},
                "test",
            ),
            (
                "before_the_deadline",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=3)},
                True,
                _read(0.99),
                {"ended": True},
                None,
            ),
            (
                "test_leads",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=4)},
                True,
                _read(0.95),
                {"ended": True, "arm": "test", "reason": "judged", "experiment": "won"},
                None,
            ),
            (
                "test_leads_but_bounces_more",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=4)},
                True,
                _read(0.95, True),
                {"ended": True, "arm": "control", "reason": "judged", "experiment": "inconclusive"},
                None,
            ),
            (
                "no_clear_leader",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=4)},
                True,
                _read(0.8),
                {"ended": True, "arm": "control", "reason": "judged", "experiment": "inconclusive"},
                None,
            ),
            (
                "judge_fails_within_an_hour",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=4, minutes=30)},
                True,
                RuntimeError(),
                {"ended": True},
                None,
            ),
            (
                "judge_fails_past_an_hour",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=5, minutes=1)},
                True,
                RuntimeError(),
                {"ended": True, "arm": "control", "reason": "judge_failed", "experiment": "inconclusive"},
                None,
            ),
            (
                "decided",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=5), "ab_test_decision": {"arm": "test"}},
                True,
                None,
                {"ended": True, "arm": "test", "released": True},
                "test",
            ),
            (
                # The resolver is gone, so nothing would send the held members.
                "resolver_gone",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=5), "ab_test_decision": {"arm": "test"}},
                True,
                None,
                {"ended": True, "arm": "test", "status": "failed"},
                "test",
            ),
            (
                "cancelled",
                {"ab_test_pilot_ended_at": NOW - timedelta(hours=5), "status": "cancelled"},
                True,
                _read(0.99),
                {"ended": True},
                None,
            ),
        ]
    )
    def test_moves_a_parked_pilot_one_step(
        self,
        _name: str,
        fields: dict[str, Any],
        settled: bool,
        read: Any,
        expected: dict[str, Any],
        released_arm: str | None,
    ) -> None:
        job = HogFlowBatchJob.objects.create(
            team=self.team,
            hog_flow=self.hog_flow,
            filters={},
            ab_test={"mode": "pilot", "flag_key": "broadcast-ab-1", "experiment_id": 1, "deadline_hours": 4},
            **{"status": "active", "ab_test_pilot_enqueued_at": NOW - timedelta(hours=1), **fields},
        )
        counts = BatchRunSendCounts(started=10, finished=10 if settled else 5, errored=0)
        resumed = MagicMock(status_code=200)
        resumed.json.return_value = {"outcome": "job_missing" if _name == "resolver_gone" else "resumed"}
        self._switched_off.return_value = _name.startswith("tests_off")
        with (
            patch(
                f"{JUDGE}.fetch_batch_run_send_counts", side_effect=[counts] if settled is not None else RuntimeError()
            ),
            patch(f"{JUDGE}.read_ab_test", side_effect=[read] if not isinstance(read, Exception) else read),
            patch(
                f"{JUDGE}.resume_hog_flow_batch_job",
                return_value=resumed,
                side_effect=requests.ConnectTimeout() if _name == "release_refused_for_a_day" else None,
            ) as resume,
            patch(f"{JUDGE}._end_experiment") as end_experiment,
        ):
            sweep_broadcast_ab_tests(NOW)

        job.refresh_from_db()
        decision = job.ab_test_decision or {}
        assert (job.ab_test_pilot_ended_at is not None) == bool(expected.get("ended"))
        assert (decision.get("arm"), decision.get("reason")) == (expected.get("arm"), expected.get("reason"))
        assert bool(decision.get("released_at")) == bool(expected.get("released"))
        assert job.status == expected.get("status", fields.get("status", "active"))
        assert [c.args[1] for c in end_experiment.call_args_list] == (
            [expected["experiment"]] if "experiment" in expected else []
        )
        assert [call.kwargs["release_arm"] for call in resume.call_args_list] == (
            [released_arm] if released_arm else []
        )


class TestReadABTest(BaseTest):
    @parameterized.expand(
        [
            ("guardrail_holds", 0.5, "control", "test"),
            # The chance is of a higher bounce rate, which a guardrail must hold back.
            ("guardrail_worse", 0.95, "control", "control"),
            ("guardrail_too_few_for_a_chance", None, "control", "control"),
            ("test_as_the_baseline", 0.5, "test", "control"),
        ]
    )
    @patch("products.experiments.backend.facade.queries.ExperimentQueryRunner")
    @patch("products.experiments.backend.facade.experiments.get_experiment")
    def test_judges_the_cached_result_the_runner_returns(
        self,
        _name: str,
        guardrail_chance: float | None,
        baseline: str,
        leader: str,
        get_experiment: MagicMock,
        runner: MagicMock,
    ) -> None:
        metric = {"kind": "ExperimentMetric", "metric_type": "funnel", "series": [{"kind": "EventsNode", "event": "x"}]}
        get_experiment.return_value = MagicMock(metrics=[metric], metrics_secondary=[metric])

        def response(chance: float | None, baseline: str = "control") -> CachedExperimentQueryResponse:
            arm = lambda key, total, chance=None: MagicMock(
                key=key, number_of_samples=100, sum=total, chance_to_win=chance
            )
            other = "test" if baseline == "control" else "control"
            fields: dict[str, Any] = {"baseline": arm(baseline, 5), "variant_results": [arm(other, 30, chance)]}
            return CachedExperimentQueryResponse.model_construct(**fields)

        runner.return_value.run.side_effect = [response(0.95, baseline), response(guardrail_chance)]

        read = read_ab_test(self.team, 1)

        assert read.leader == leader


class TestBroadcastABTestSweepTask(SimpleTestCase):
    def test_a_sweep_still_running_keeps_the_next_from_starting(self) -> None:
        cache.add(BROADCAST_SWEEP_LOCK_KEY, True)
        self.addCleanup(cache.delete, BROADCAST_SWEEP_LOCK_KEY)

        with patch("products.workflows.backend.tasks.ab_tests.sweep_broadcast_ab_tests") as sweep:
            sweep_broadcast_ab_tests_task()

        sweep.assert_not_called()
