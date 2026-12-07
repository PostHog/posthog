from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, patch

from django.db import connection
from django.db.models.signals import post_save
from django.test import TestCase, override_settings
from django.utils import timezone

import requests
from celery.exceptions import Retry
from parameterized import parameterized

from posthog.models.team import Team
from posthog.models.team.util import delete_team_records
from posthog.models.user import User
from posthog.test.fixtures import create_app_metric2

from products.cohorts.backend.facade.ready_signals import realtime_cohort_ready
from products.cohorts.backend.models.cohort import Cohort, CohortType
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job import (
    REALTIME_COHORT_WAIT_LIMIT,
    handle_hog_flow_batch_job_created,
)
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig
from products.workflows.backend.services.batch_run_outcome import settle_batch_job_outcome
from products.workflows.backend.tasks.batch_jobs import BATCH_RUN_SETTLE_MAX_RETRIES, settle_batch_run_outcome
from products.workflows.backend.utils.audience_snapshot import AUDIENCE_SNAPSHOT_WAIT_LIMIT


@override_settings(REALTIME_COHORT_TEAM_ALLOWLIST="all")
class TestHogFlowBatchJob(TestCase):
    def setUp(self):
        super().setUp()
        org, team, user = User.objects.bootstrap("Test org", "ben@posthog.com", None)
        self.team = team
        self.user = user
        self.org = org

        # Create a HogFlow for testing
        self.hog_flow = HogFlow.objects.create(
            team=self.team,
            name="Test Flow",
            actions=[
                {
                    "id": "trigger_node",
                    "name": "trigger_1",
                    "type": "trigger",
                    "config": {
                        "type": "event",
                        "filters": {
                            "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                        },
                    },
                }
            ],
        )

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_hog_flow_batch_job_creation(self, mock_create_invocation):
        batch_job = HogFlowBatchJob.objects.create(
            team=self.team,
            hog_flow=self.hog_flow,
            created_by=self.user,
            variables=[{"key": "event_name", "value": "$pageview"}],
        )

        assert batch_job.team == self.team
        assert batch_job.hog_flow == self.hog_flow
        assert batch_job.created_by == self.user
        assert batch_job.status == HogFlowBatchJob.State.QUEUED
        assert batch_job.variables == [{"key": "event_name", "value": "$pageview"}]
        assert str(batch_job) == f"HogFlow batch run {batch_job.id}"
        mock_create_invocation.assert_called_once()

    @parameterized.expand(
        [
            ("without_a_rate_limit", None, 3000, None),
            ("with_a_qualifying_rate_limit", {"count": 60, "period": "hour"}, 60 * 24 * 7, None),
            ("when_the_call_times_out", {"count": 60, "period": "hour"}, 60 * 24 * 7, requests.ReadTimeout()),
        ]
    )
    @override_settings(
        WORKFLOWS_EMAIL_TIER_MODE="enforce",
        WORKFLOWS_EMAIL_TIER_DAILY_CAPS=[100, 1000, 3000],
        WORKFLOWS_EMAIL_TIER_BATCH_AUDIENCE_CAPS=[100, 1000, 3000],
        WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAILY_SHARE=0.5,
        WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAYS=7,
        HOGFLOW_BATCH_TRIGGER_ELEVATED_TEAM_IDS=set(),
    )
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_dispatch_caps_the_audience_with_the_workflows_rate_limit(
        self, _name, email_rate_limit, expected_cap, invocation_error, mock_create_invocation
    ):
        TeamWorkflowsConfig.objects.update_or_create(team=self.team, defaults={"email_sending_tier": 2})
        self.hog_flow.actions = [*self.hog_flow.actions, {"id": "email", "type": "function_email", "config": {}}]
        self.hog_flow.email_sending_rate_limit = email_rate_limit
        self.hog_flow.save()
        mock_create_invocation.side_effect = invocation_error

        with pytest.raises(type(invocation_error)) if invocation_error else nullcontext():
            HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow)

        assert mock_create_invocation.call_args.kwargs["max_audience_size"] == expected_cap
        # A timed-out call may still have queued the resolver, so the cap that locks the rate limit stays recorded.
        assert HogFlowBatchJob.objects.get(hog_flow=self.hog_flow).max_audience_size == expected_cap

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_batch_jobs_do_not_block_team_deletion(self, _mock_create_invocation):
        HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow)

        delete_team_records([self.team.id])
        # Deferred foreign keys fail at COMMIT, which a TestCase never reaches.
        connection.check_constraints()

        assert not Team.objects.filter(id=self.team.id).exists()

    @parameterized.expand(
        [
            ("single_realtime_cohort", "realtime", None, True),
            ("realtime_cohort_with_another_condition", "realtime", "with_property", False),
            # Postgres membership can't exclude test accounts, so that audience keeps the Django query.
            ("realtime_cohort_with_test_account_filter", "realtime", "test_accounts", False),
            ("non_realtime_cohort", "not_realtime", None, False),
        ]
    )
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_hog_flow_batch_job_dispatch_names_a_realtime_cohort_audience(
        self, _name, cohort_kind, shape, expect_realtime, mock_create_invocation
    ):
        behavioral = {
            "properties": {
                "type": "AND",
                "values": [
                    {
                        "key": "$pageview",
                        "event_type": "events",
                        "time_value": 30,
                        "time_interval": "day",
                        "value": "performed_event",
                        "type": "behavioral",
                    }
                ],
            }
        }
        cohort = Cohort.objects.create(
            team=self.team,
            name="c",
            filters=behavioral,
            cohort_type=CohortType.REALTIME if cohort_kind == "realtime" else None,
            realtime_enabled_at=timezone.now(),
            last_backfill_events_at=datetime(2026, 1, 1, tzinfo=UTC),
            last_backfill_person_properties_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        properties: list[dict] = [{"key": "id", "type": "cohort", "value": cohort.pk, "operator": "in"}]
        if shape == "with_property":
            properties.append({"key": "plan", "type": "person", "value": "pro", "operator": "exact"})

        filters: dict = {"properties": properties}
        if shape == "test_accounts":
            filters["filter_test_accounts"] = True

        HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, filters=filters)

        expected = {"id": cohort.pk, "team_id": self.team.pk} if expect_realtime else None
        assert mock_create_invocation.call_args.kwargs["realtime_cohort"] == expected

    def _realtime_cohort(self, *, ready: bool) -> Cohort:
        stamp = datetime(2026, 1, 1, tzinfo=UTC) if ready else None
        return Cohort.objects.create(
            team=self.team,
            name="c",
            cohort_type=CohortType.REALTIME,
            realtime_enabled_at=timezone.now(),
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 30,
                            "time_interval": "day",
                            "value": "performed_event",
                            "type": "behavioral",
                        }
                    ],
                }
            },
            last_backfill_events_at=stamp,
            last_backfill_person_properties_at=stamp,
        )

    def _realtime_audience(self, cohort: Cohort) -> dict:
        return {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk, "operator": "in"}]}

    @parameterized.expand(
        [
            ("persons_audience", {"audience_type": "persons"}, True),
            # Account audiences and realtime cohorts keep their own paging paths.
            ("accounts_audience", {"audience_type": "accounts"}, False),
        ]
    )
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_hog_flow_batch_job_asks_the_resolver_to_snapshot_a_person_audience(
        self, _name, filters, expect_snapshot, mock_create_invocation
    ):
        job = HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, filters=filters)

        audience_snapshot = mock_create_invocation.call_args.kwargs["audience_snapshot"]
        if expect_snapshot:
            assert audience_snapshot == {"wait_until": (job.created_at + AUDIENCE_SNAPSHOT_WAIT_LIMIT).isoformat()}
        else:
            assert audience_snapshot is None
        assert job.status == HogFlowBatchJob.State.QUEUED

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_realtime_cohort_audience_is_not_snapshotted(self, mock_create_invocation):
        cohort = self._realtime_cohort(ready=True)

        HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, filters=self._realtime_audience(cohort))

        assert mock_create_invocation.call_args.kwargs["audience_snapshot"] is None

    @parameterized.expand(
        [
            ("published", None),
            # The send is already accepted, so a broker failure must not fail the request.
            ("publish_fails", ConnectionError("broker unavailable")),
        ]
    )
    @patch("products.workflows.backend.tasks.batch_jobs.resume_batch_jobs_waiting_for_realtime_cohort.delay")
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_hog_flow_batch_job_parks_its_resolver_while_the_cohort_calculates(
        self, _name, publish_error, mock_create_invocation, mock_resume_task
    ):
        mock_resume_task.side_effect = publish_error
        cohort = self._realtime_cohort(ready=False)

        with self.captureOnCommitCallbacks(execute=True):
            job = HogFlowBatchJob.objects.create(
                team=self.team, hog_flow=self.hog_flow, filters=self._realtime_audience(cohort)
            )

        job.refresh_from_db()
        assert job.status == HogFlowBatchJob.State.WAITING
        assert mock_create_invocation.call_args.kwargs["realtime_cohort"] == {
            "id": cohort.pk,
            "team_id": self.team.pk,
            "wait_until": (job.created_at + REALTIME_COHORT_WAIT_LIMIT).isoformat(),
        }
        # A cohort that finished between the readiness check and the park still wakes the run.
        mock_resume_task.assert_called_once_with(self.team.pk, cohort.pk)

    @parameterized.expand(
        [
            ("resumed", "calculated", 200, "resumed", "queued", True, False),
            # A second wake of the same run is a no-op on the CDP side.
            ("already_resumed", "calculated", 200, "already_resumed", "queued", True, False),
            ("still_calculating", "calculating", 200, "resumed", "waiting", False, False),
            # The stamps are set, but the pipeline doesn't keep the membership current for this team.
            ("team_off_realtime_allowlist", "off_allowlist", 200, "resumed", "waiting", False, False),
            # A running resolver can still need the wake, so the task retries.
            ("resolver_running", "calculated", 409, "job_running", "waiting", True, True),
            ("cdp_api_error", "calculated", 503, None, "waiting", True, True),
            # The resolver already ran, so there is nothing left to wake.
            ("resolver_finished", "calculated", 200, "job_completed", "waiting", True, False),
            ("another_cohort", "another_cohort", 200, "resumed", "waiting", False, False),
            # The run parked on this cohort, so it resumes even after an edit drops the behavioral filter.
            ("now_property_only", "property_only", 200, "resumed", "queued", True, False),
        ]
    )
    @patch("products.workflows.backend.services.batch_jobs.resume_hog_flow_batch_job")
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_ready_cohort_resumes_the_runs_parked_on_it(
        self,
        _name,
        cohort_state,
        resume_status,
        resume_outcome,
        expected_status,
        expect_resume,
        expect_retry,
        _mock_create_invocation,
        mock_resume,
    ):
        cohort = self._realtime_cohort(ready=False)
        job = HogFlowBatchJob.objects.create(
            team=self.team, hog_flow=self.hog_flow, filters=self._realtime_audience(cohort)
        )
        if cohort_state == "property_only":
            Cohort.objects.filter(pk=cohort.pk).update(
                filters={
                    "properties": {
                        "type": "AND",
                        "values": [{"key": "plan", "type": "person", "value": "pro", "operator": "exact"}],
                    }
                }
            )
        if cohort_state != "calculating":
            Cohort.objects.filter(pk=cohort.pk).update(
                last_backfill_events_at=datetime(2026, 1, 1, tzinfo=UTC),
                last_backfill_person_properties_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ready_cohort = self._realtime_cohort(ready=True) if cohort_state == "another_cohort" else cohort
        mock_resume.return_value.status_code = resume_status
        mock_resume.return_value.json.return_value = (
            {"outcome": resume_outcome} if resume_outcome else {"error": "unavailable"}
        )

        allowlist = "none" if cohort_state == "off_allowlist" else "all"
        with (
            override_settings(REALTIME_COHORT_TEAM_ALLOWLIST=allowlist),
            pytest.raises(Retry) if expect_retry else nullcontext(),
        ):
            realtime_cohort_ready.send(sender=Cohort, team_id=self.team.pk, cohort_id=ready_cohort.pk)

        job.refresh_from_db()
        assert job.status == expected_status
        assert mock_resume.called == expect_resume
        if expect_resume:
            assert mock_resume.call_args.kwargs == {
                "team_id": self.team.pk,
                "hog_flow_id": str(self.hog_flow.id),
                "batch_job_id": str(job.id),
            }

    @override_settings(REALTIME_COHORT_TEAM_ALLOWLIST="all")
    @patch("products.workflows.backend.services.batch_jobs.resume_hog_flow_batch_job")
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_cohort_edited_mid_resume_leaves_the_remaining_runs_waiting(self, _mock_create_invocation, mock_resume):
        cohort = self._realtime_cohort(ready=False)
        jobs = [
            HogFlowBatchJob.objects.create(
                team=self.team, hog_flow=self.hog_flow, filters=self._realtime_audience(cohort)
            )
            for _ in range(2)
        ]
        Cohort.objects.filter(pk=cohort.pk).update(
            last_backfill_events_at=datetime(2026, 1, 1, tzinfo=UTC),
            last_backfill_person_properties_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        def resume_then_edit(**kwargs):
            Cohort.objects.filter(pk=cohort.pk).update(last_backfill_events_at=None)
            response = MagicMock(status_code=200)
            response.json.return_value = {"outcome": "resumed"}
            return response

        mock_resume.side_effect = resume_then_edit

        realtime_cohort_ready.send(sender=Cohort, team_id=self.team.pk, cohort_id=cohort.pk)

        statuses = sorted(HogFlowBatchJob.objects.filter(pk__in=[j.pk for j in jobs]).values_list("status", flat=True))
        assert statuses == ["queued", "waiting"]
        assert mock_resume.call_count == 1

    @parameterized.expand(
        [
            ("rejected", requests.HTTPError("400 Client Error", response=MagicMock(status_code=400)), "failed"),
            ("never_connected", requests.ConnectTimeout("connect timed out"), "failed"),
            # The request may have reached the CDP API, so a stop must still reach the resolver.
            ("no_response", requests.ReadTimeout("read timed out"), "queued"),
        ]
    )
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_failed_dispatch_fails_the_run_only_when_no_resolver_was_queued(
        self, _name, error, expected_status, mock_create_invocation
    ):
        mock_create_invocation.return_value.raise_for_status.side_effect = error

        with pytest.raises(type(error)):
            HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, variables=[])

        assert list(HogFlowBatchJob.objects.filter(hog_flow=self.hog_flow).values_list("status", flat=True)) == [
            expected_status
        ]

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_hog_flow_batch_job_can_fail(self, mock_create_invocation):
        batch_job = HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, variables=[])

        batch_job.status = HogFlowBatchJob.State.FAILED
        batch_job.save()
        batch_job.refresh_from_db()
        assert batch_job.status == HogFlowBatchJob.State.FAILED

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    @patch("products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.handle_hog_flow_batch_job_created")
    def test_hog_flow_batch_job_created_signal(self, mock_handler, mock_create_invocation):
        # Disconnect the signal temporarily to test it

        post_save.disconnect(handle_hog_flow_batch_job_created, sender=HogFlowBatchJob)

        try:
            # Reconnect with our mock
            post_save.connect(mock_handler, sender=HogFlowBatchJob)

            batch_job = HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, variables=[])

            mock_handler.assert_called_once()
            call_kwargs = mock_handler.call_args[1]
            assert call_kwargs["sender"] == HogFlowBatchJob
            assert call_kwargs["instance"] == batch_job
            assert call_kwargs["created"] is True
        finally:
            # Reconnect the original signal
            post_save.disconnect(mock_handler, sender=HogFlowBatchJob)
            post_save.connect(handle_hog_flow_batch_job_created, sender=HogFlowBatchJob)

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_hog_flow_batch_job_without_created_by(self, mock_create_invocation):
        batch_job = HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, variables=[])

        assert batch_job.created_by is None
        assert batch_job.team == self.team

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    def test_hog_flow_batch_job_complex_variables(self, mock_create_invocation):
        variables = [
            {"key": "first_name", "value": "John"},
            {"key": "last_name", "value": "Doe"},
            {"key": "email", "value": "john@posthog.com"},
        ]
        batch_job = HogFlowBatchJob.objects.create(team=self.team, hog_flow=self.hog_flow, variables=variables)

        assert batch_job.variables == variables


class TestBatchRunOutcome(ClickhouseTestMixin, BaseTest):
    def _fanned_out_run(
        self, step_failures: dict[str, int], *, started: int, finished: int, aborted: int, status: str = "active"
    ) -> HogFlowBatchJob:
        hog_flow = HogFlow.objects.create(
            team=self.team,
            name="Broadcast",
            actions=[{"id": "email", "type": "function_email"}, {"id": "webhook", "type": "function"}],
        )
        with patch(
            "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
        ):
            job = HogFlowBatchJob.objects.create(team=self.team, hog_flow=hog_flow, status=status)

        def record(metric_name: str, count: int, instance_id: str = "") -> None:
            if count:
                create_app_metric2(
                    team_id=self.team.id,
                    app_source="hog_flow",
                    timestamp=job.created_at,
                    app_source_id=str(job.id),
                    instance_id=instance_id,
                    metric_name=metric_name,
                    count=count,
                )

        record("triggered", started)
        record("succeeded", finished - aborted)
        record("failed", aborted)
        for step, count in step_failures.items():
            record("failed", count, instance_id=step)
        return job

    @parameterized.expand(
        [
            ("no_send_errored", {}, 0, "completed"),
            ("some_sends_errored", {"email": 1}, 0, "partially_failed"),
            ("every_send_errored", {"email": 3}, 0, "failed"),
            ("every_send_errored_and_aborted_the_run", {"email": 3}, 3, "failed"),
            ("the_same_people_errored_at_two_steps", {"email": 2, "webhook": 2}, 0, "partially_failed"),
            ("every_send_delivered_and_a_later_webhook_errored", {"webhook": 3}, 0, "completed"),
        ]
    )
    def test_settled_run_status_follows_its_errored_sends(self, _name, step_failures, aborted, expected_status):
        job = self._fanned_out_run(step_failures, started=3, finished=3, aborted=aborted)

        assert settle_batch_job_outcome(team_id=self.team.id, batch_job_id=str(job.id), final_check=False)
        job.refresh_from_db()
        assert job.status == expected_status

    @parameterized.expand(
        [
            ("still_sending", "active", 3, False, False, "active"),
            ("still_sending_final_check", "active", 3, True, False, "active"),
            ("metrics_not_arrived", "active", 0, False, False, "active"),
            ("marked_completed_by_an_older_release", "completed", 3, False, False, "completed"),
            ("marked_completed_by_an_older_release_final_check", "completed", 3, True, True, "partially_failed"),
        ]
    )
    def test_unsettled_run_keeps_its_status(self, _name, status, started, final_check, check_ended, expected_status):
        job = self._fanned_out_run({"email": 1}, started=started, finished=min(started, 1), aborted=0, status=status)

        assert (
            settle_batch_job_outcome(team_id=self.team.id, batch_job_id=str(job.id), final_check=final_check)
            is check_ended
        )
        job.refresh_from_db()
        assert job.status == expected_status

    @parameterized.expand(
        [("just_fanned_out", timedelta(minutes=5), "active"), ("an_hour_ago", timedelta(hours=2), "completed")]
    )
    def test_run_that_started_no_one_completes_once_its_metrics_had_time_to_arrive(
        self, _name, fanned_out_ago, expected
    ):
        job = self._fanned_out_run({}, started=0, finished=0, aborted=0)
        HogFlowBatchJob.objects.filter(id=job.id).update(updated_at=timezone.now() - fanned_out_ago)

        settle_batch_job_outcome(team_id=self.team.id, batch_job_id=str(job.id), final_check=False)

        job.refresh_from_db()
        assert job.status == expected

    @parameterized.expand(
        [
            ("still_sending", 2, None, "active", True),
            ("clickhouse_errors", 3, ConnectionError("clickhouse unavailable"), "active", True),
            ("finished", 3, None, "completed", False),
        ]
    )
    def test_check_after_a_day_of_retries_keeps_checking_until_the_run_settles(
        self, _name, finished, clickhouse_error, expected_status, checks_again
    ):
        job = self._fanned_out_run({}, started=3, finished=finished, aborted=0)

        with (
            patch.object(settle_batch_run_outcome, "apply_async") as mock_queue,
            patch("products.workflows.backend.services.batch_run_outcome.sync_execute", side_effect=clickhouse_error)
            if clickhouse_error
            else nullcontext(),
        ):
            result = settle_batch_run_outcome.apply(
                args=(self.team.id, str(job.id)), retries=BATCH_RUN_SETTLE_MAX_RETRIES, throw=False
            )

        assert result.successful()
        job.refresh_from_db()
        assert job.status == expected_status
        assert mock_queue.called is checks_again
        if checks_again:
            assert mock_queue.call_args.kwargs == {
                "args": (self.team.id, str(job.id)),
                "countdown": 30 * 60,
                "retries": BATCH_RUN_SETTLE_MAX_RETRIES,
            }
