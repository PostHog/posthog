from datetime import timedelta
from io import StringIO
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.utils import timezone

from celery.exceptions import Retry
from parameterized import parameterized

from posthog.models.activity_logging.activity_log import ActivityLog

from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.models.hog_flow_schedule import HogFlowSchedule
from products.workflows.backend.services.batch_run_outcome import BatchRunSendCounts, settle_batch_job_outcome
from products.workflows.backend.services.finished_broadcasts import BroadcastCheck, archive_broadcast_if_finished
from products.workflows.backend.tasks.batch_jobs import (
    BROADCAST_ARCHIVE_FIRST_CHECK_SECONDS,
    BROADCAST_ARCHIVE_MAX_RETRIES,
    archive_broadcast_when_finished,
)

SERVICE = "products.workflows.backend.services.finished_broadcasts"
OUTCOME = "products.workflows.backend.services.batch_run_outcome"
TRIGGER = {"id": "trigger", "name": "Audience", "type": "trigger", "config": {"type": "batch", "filters": {}}}
EMAIL = {"id": "email", "name": "Email", "type": "function_email", "config": {"inputs": {}}}
PUSH = {"id": "push", "name": "Push", "type": "function_push", "config": {"inputs": {}}}
EXIT = {"id": "exit", "name": "Exit", "type": "exit", "config": {}}
DELAY = {"id": "delay", "name": "Delay", "type": "delay", "config": {"delay_duration": "1d"}}
SPLIT = {"id": "split", "name": "A/B", "type": "random_cohort_branch", "config": {"cohorts": []}}


def in_flight(count: Any) -> MagicMock:
    response = MagicMock(status_code=200)
    response.json.return_value = {"count": count, "by_action": {}, "position_unknown": 0}
    return response


class TestArchiveFinishedBroadcast(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.two_hours_ago = timezone.now() - timedelta(hours=2)
        self.flag = patch(f"{SERVICE}.posthoganalytics.feature_enabled", return_value=True)
        self.flag_mock = self.flag.start()
        self.addCleanup(self.flag.stop)
        self.count = patch(f"{SERVICE}.get_hog_flow_in_flight_count", return_value=in_flight(0))
        self.count_mock = self.count.start()
        self.addCleanup(self.count.stop)
        self.reload = patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
        self.reload_mock = self.reload.start()
        self.addCleanup(self.reload.stop)

    def _broadcast(
        self,
        actions: list[dict] | None = None,
        origin_product: str | None = "broadcasts",
        job: str | None = "completed",
    ) -> HogFlow:
        flow = HogFlow.objects.create(
            team=self.team,
            name="Spring sale",
            status=HogFlow.State.ACTIVE,
            origin_product=origin_product,
            trigger=TRIGGER["config"],
            actions=actions or [TRIGGER, EMAIL, EXIT],
        )
        if job is not None:
            # bulk_create skips the post_save hook that would dispatch the run to the CDP API.
            HogFlowBatchJob.objects.bulk_create([HogFlowBatchJob(team=self.team, hog_flow=flow, status=job)])
        self._age(flow)
        return flow

    def _age(self, flow: HogFlow) -> None:
        HogFlow.objects.filter(pk=flow.pk).update(updated_at=self.two_hours_ago)
        HogFlowBatchJob.objects.filter(hog_flow=flow).update(updated_at=self.two_hours_ago)
        HogFlowSchedule.objects.filter(hog_flow=flow).update(updated_at=self.two_hours_ago)

    def _schedule(self, flow: HogFlow, status: str) -> None:
        HogFlowSchedule.objects.create(
            team=self.team, hog_flow=flow, rrule="FREQ=WEEKLY;COUNT=3", starts_at=self.two_hours_ago, status=status
        )
        self._age(flow)

    def _check(self, flow: HogFlow, batch_job_id: UUID | None = None) -> BroadcastCheck:
        if batch_job_id is None:
            batch_job_id = (
                HogFlowBatchJob.objects.filter(hog_flow=flow)
                .order_by("-created_at")
                .values_list("id", flat=True)
                .first()
            )
        with self.captureOnCommitCallbacks(execute=True):
            return archive_broadcast_if_finished(team_id=self.team.id, hog_flow_id=flow.id, batch_job_id=batch_job_id)

    @parameterized.expand(
        [
            ("email broadcast", [TRIGGER, EMAIL, EXIT], "completed"),
            ("push broadcast", [TRIGGER, PUSH, EXIT], "completed"),
            ("partially failed send", [TRIGGER, EMAIL, EXIT], "partially_failed"),
        ]
    )
    def test_archives_a_finished_broadcast_as_a_system_change(self, _name: str, actions: list, job: str) -> None:
        flow = self._broadcast(actions=actions, job=job)
        self._schedule(flow, HogFlowSchedule.Status.COMPLETED)

        assert self._check(flow) == BroadcastCheck.ARCHIVED

        flow.refresh_from_db()
        assert (flow.status, flow.disabled_from_active, flow.archived_as_sent) == (HogFlow.State.ARCHIVED, True, True)
        self.reload_mock.assert_called_once_with(team_id=self.team.id, hog_flow_ids=[str(flow.id)])
        [entry] = list(ActivityLog.objects.filter(scope="HogFlow", item_id=str(flow.id)))
        assert (entry.activity, entry.is_system, entry.user) == ("updated", True, None)
        assert entry.detail is not None
        status_change = next(c for c in entry.detail["changes"] if c["field"] == "status")
        assert (status_change["before"], status_change["after"]) == ("active", "archived")

    @parameterized.expand(
        [
            ("runs still in the job queue", {"in_flight": in_flight(3)}, BroadcastCheck.STILL_SENDING),
            ("job queue count unavailable", {"in_flight": ConnectionError()}, BroadcastCheck.COUNT_UNAVAILABLE),
            ("job queue count malformed", {"in_flight": in_flight(None)}, BroadcastCheck.COUNT_UNAVAILABLE),
            ("job queue count is a boolean", {"in_flight": in_flight(False)}, BroadcastCheck.COUNT_UNAVAILABLE),
            ("batch run waiting", {"job": "waiting"}, BroadcastCheck.MORE_TO_SEND),
            ("batch run queued", {"job": "queued"}, BroadcastCheck.MORE_TO_SEND),
            ("batch run sending", {"job": "active"}, BroadcastCheck.MORE_TO_SEND),
            ("never sent", {"job": None}, BroadcastCheck.NEVER_SENT),
            ("last send failed", {"job": "failed"}, BroadcastCheck.LAST_SEND_FAILED),
            ("last send stopped", {"job": "cancelled"}, BroadcastCheck.LAST_SEND_FAILED),
            ("resend failed after a send", {"later_job": "failed"}, BroadcastCheck.LAST_SEND_FAILED),
            ("older send still queued", {"job": "queued", "later_job": "completed"}, BroadcastCheck.STILL_SENDING),
            # The newer send queues its own check once it settles, and may still settle failed.
            ("newer send not settled yet", {"newer_job": "completed"}, BroadcastCheck.NEWER_SEND),
            ("last occurrence claimed half an hour ago", {"recent_schedule": True}, BroadcastCheck.RECENTLY_CHANGED),
            ("recurring", {"schedule": HogFlowSchedule.Status.ACTIVE}, BroadcastCheck.MORE_TO_SEND),
            ("paused schedule", {"schedule": HogFlowSchedule.Status.PAUSED}, BroadcastCheck.MORE_TO_SEND),
            ("batch run finished a moment ago", {"recent_job": True}, BroadcastCheck.RECENTLY_CHANGED),
            ("batch workflow not tagged as a broadcast", {"origin_product": None}, BroadcastCheck.NOT_A_BROADCAST),
            ("broadcast with a delay", {"actions": [TRIGGER, DELAY, EMAIL, EXIT]}, BroadcastCheck.NOT_A_BROADCAST),
            ("broadcast with an A/B split", {"actions": [TRIGGER, SPLIT, EMAIL]}, BroadcastCheck.NOT_A_BROADCAST),
            ("flag off for the team", {"flag": False}, BroadcastCheck.NOT_ROLLED_OUT),
        ]
    )
    def test_leaves_the_broadcast_active(self, _name: str, case: dict, expected: BroadcastCheck) -> None:
        flow = self._broadcast(
            actions=case.get("actions"),
            origin_product=case.get("origin_product", "broadcasts"),
            job=case.get("job", "completed"),
        )
        if "schedule" in case:
            self._schedule(flow, case["schedule"])
        if "later_job" in case:
            HogFlowBatchJob.objects.bulk_create(
                [HogFlowBatchJob(team=self.team, hog_flow=flow, status=case["later_job"])]
            )
            self._age(flow)
        checked_job_id = HogFlowBatchJob.objects.filter(hog_flow=flow).values_list("id", flat=True).first()
        if "newer_job" in case:
            HogFlowBatchJob.objects.bulk_create(
                [HogFlowBatchJob(team=self.team, hog_flow=flow, status=case["newer_job"])]
            )
            self._age(flow)
        if case.get("recent_schedule"):
            self._schedule(flow, HogFlowSchedule.Status.COMPLETED)
            HogFlowSchedule.objects.filter(hog_flow=flow).update(updated_at=timezone.now() - timedelta(minutes=30))
        if case.get("recent_job"):
            HogFlowBatchJob.objects.filter(hog_flow=flow).update(updated_at=timezone.now())
        if isinstance(case.get("in_flight"), Exception):
            self.count_mock.side_effect = case["in_flight"]
        elif "in_flight" in case:
            self.count_mock.return_value = case["in_flight"]
        if case.get("flag") is False:
            self.flag_mock.return_value = False

        assert self._check(flow, checked_job_id if "newer_job" in case else None) == expected

        flow.refresh_from_db()
        assert flow.status == HogFlow.State.ACTIVE
        self.reload_mock.assert_not_called()

    def test_leaves_the_broadcast_active_when_a_run_starts_after_the_queue_check(self) -> None:
        flow = self._broadcast()

        def start_a_run(**_kwargs: object) -> MagicMock:
            HogFlowBatchJob.objects.bulk_create([HogFlowBatchJob(team=self.team, hog_flow=flow, status="queued")])
            return in_flight(0)

        self.count_mock.side_effect = start_a_run

        assert self._check(flow) == BroadcastCheck.NEWER_SEND
        flow.refresh_from_db()
        assert flow.status == HogFlow.State.ACTIVE

    @parameterized.expand(
        [
            ("broadcast settles completed", "broadcasts", BatchRunSendCounts(started=2, finished=2, errored=0), True),
            (
                "broadcast settles partially failed",
                "broadcasts",
                BatchRunSendCounts(started=2, finished=2, errored=1),
                True,
            ),
            ("broadcast settles failed", "broadcasts", BatchRunSendCounts(started=2, finished=2, errored=2), False),
            ("broadcast still sending", "broadcasts", BatchRunSendCounts(started=2, finished=1, errored=0), False),
            ("batch workflow settles completed", None, BatchRunSendCounts(started=2, finished=2, errored=0), False),
            (
                "flag off for the team",
                "broadcasts",
                BatchRunSendCounts(started=2, finished=2, errored=0),
                False,
                False,
            ),
        ]
    )
    def test_a_settled_send_queues_the_first_check(
        self, _name: str, origin_product: str | None, counts: BatchRunSendCounts, queued: bool, flag: bool = True
    ) -> None:
        self.flag_mock.return_value = flag
        flow = self._broadcast(origin_product=origin_product, job="completed")
        job = HogFlowBatchJob.objects.get(hog_flow=flow)

        # The run's send counts come from ClickHouse app metrics.
        with (
            patch(f"{OUTCOME}.fetch_batch_run_send_counts", return_value=counts),
            patch.object(archive_broadcast_when_finished, "apply_async") as enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            settle_batch_job_outcome(team_id=self.team.id, batch_job_id=str(job.id), final_check=False)

        if queued:
            enqueue.assert_called_once_with(
                args=(self.team.id, str(flow.id), str(job.id)), countdown=BROADCAST_ARCHIVE_FIRST_CHECK_SECONDS
            )
        else:
            enqueue.assert_not_called()

    def test_a_broker_error_fails_the_settle_before_the_status_write(self) -> None:
        flow = self._broadcast(job="completed")
        job = HogFlowBatchJob.objects.get(hog_flow=flow)

        with (
            patch(
                f"{OUTCOME}.fetch_batch_run_send_counts",
                return_value=BatchRunSendCounts(started=2, finished=2, errored=1),
            ),
            patch.object(archive_broadcast_when_finished, "apply_async", side_effect=ConnectionError()),
            self.assertRaises(ConnectionError),
        ):
            settle_batch_job_outcome(team_id=self.team.id, batch_job_id=str(job.id), final_check=False)

        job.refresh_from_db()
        assert job.status == "completed"

    def test_the_check_retries_while_sends_are_queued_then_gives_up(self) -> None:
        flow = self._broadcast()
        job = HogFlowBatchJob.objects.get(hog_flow=flow)
        self.count_mock.return_value = in_flight(2)

        with self.assertRaises(Retry):
            archive_broadcast_when_finished.apply(args=(self.team.id, str(flow.id), str(job.id)), retries=0)
        result = archive_broadcast_when_finished.apply(
            args=(self.team.id, str(flow.id), str(job.id)), retries=BROADCAST_ARCHIVE_MAX_RETRIES
        )

        assert result.state == "SUCCESS"
        flow.refresh_from_db()
        assert flow.status == HogFlow.State.ACTIVE

    @parameterized.expand(
        [("dry run", [], "would_archive: 1", "active"), ("apply", ["--apply"], "archived: 1", "archived")]
    )
    def test_backfill_command(self, _name: str, flags: list[str], line: str, status: str) -> None:
        finished = self._broadcast()
        recurring = self._broadcast()
        self._schedule(recurring, HogFlowSchedule.Status.ACTIVE)
        self.flag_mock.return_value = False
        out = StringIO()

        with self.captureOnCommitCallbacks(execute=True):
            call_command("archive_finished_broadcasts", "--team-id", str(self.team.id), *flags, stdout=out)

        assert line in out.getvalue()
        assert "more_to_send: 1" in out.getvalue()
        finished.refresh_from_db()
        recurring.refresh_from_db()
        assert (finished.status, recurring.status) == (status, HogFlow.State.ACTIVE)

    @parameterized.expand([("restore as draft", "draft"), ("archive by hand", "archived")])
    def test_a_status_a_person_sets_clears_the_sent_mark(self, _name: str, status: str) -> None:
        flow = self._broadcast()
        assert self._check(flow) == BroadcastCheck.ARCHIVED

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow.id}", {"status": status}, format="json"
        )

        assert response.status_code == 200, response.json()
        assert response.json()["archived_as_sent"] is False
        flow.refresh_from_db()
        assert (flow.status, flow.archived_as_sent) == (status, False)


class TestRetryRestoresArchivedBroadcast(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.reload = patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
        self.reload.start()
        self.addCleanup(self.reload.stop)
        self.rerun = patch("products.workflows.backend.presentation.views.hog_flow.rerun_hog_invocations")
        self.rerun_mock = self.rerun.start()
        self.rerun_mock.return_value = MagicMock(status_code=200, json=lambda: {"queued_count": 1, "skipped_count": 0})
        self.addCleanup(self.rerun.stop)
        self.dispatch = patch(
            "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
        )
        self.dispatch.start()
        self.addCleanup(self.dispatch.stop)

    def _archived_broadcast(
        self, archived_as_sent: bool, actions: list[dict] | None = None
    ) -> tuple[HogFlow, HogFlowBatchJob]:
        flow = HogFlow.objects.create(
            team=self.team,
            name="Spring sale",
            status=HogFlow.State.ARCHIVED,
            disabled_from_active=True,
            archived_as_sent=archived_as_sent,
            origin_product="broadcasts",
            trigger=TRIGGER["config"],
            actions=actions or [TRIGGER, EMAIL, EXIT],
        )
        [job] = HogFlowBatchJob.objects.bulk_create(
            [HogFlowBatchJob(team=self.team, hog_flow=flow, status="partially_failed")]
        )
        return flow, job

    def _retry(self, flow: HogFlow, endpoint: str) -> Any:
        body = (
            {"filter": {"window_start": "2026-10-13T00:00:00Z", "window_end": "2026-10-14T00:00:00Z"}}
            if endpoint == "rerun"
            else {}
        )
        with patch.object(archive_broadcast_when_finished, "apply_async") as enqueue:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}/{endpoint}/", body, format="json"
            )
        return response, enqueue

    @parameterized.expand([("rerun",), ("batch_jobs",)])
    def test_a_retry_makes_a_broadcast_archived_after_its_send_active_again(self, endpoint: str) -> None:
        flow, job = self._archived_broadcast(archived_as_sent=True)

        response, enqueue = self._retry(flow, endpoint)

        assert response.status_code == 200, response.json()
        flow.refresh_from_db()
        assert (flow.status, flow.archived_as_sent, flow.disabled_from_active) == (HogFlow.State.ACTIVE, False, False)
        enqueue.assert_called_once_with(
            args=(self.team.id, str(flow.id), str(job.id)), countdown=BROADCAST_ARCHIVE_FIRST_CHECK_SECONDS
        )
        entry = ActivityLog.objects.filter(scope="HogFlow", item_id=str(flow.id), activity="updated").get()
        assert entry.user == self.user
        if endpoint == "rerun":
            self.rerun_mock.assert_called_once()
        else:
            assert HogFlowBatchJob.objects.filter(hog_flow=flow).count() == 2

    @parameterized.expand(
        [
            ("archived by hand, rerun", "rerun", 200, False, None),
            ("archived by hand, send", "batch_jobs", 400, False, None),
            ("graph no longer a plain broadcast, rerun", "rerun", 200, True, [TRIGGER, DELAY, EMAIL, EXIT]),
            ("graph no longer a plain broadcast, send", "batch_jobs", 400, True, [TRIGGER, DELAY, EMAIL, EXIT]),
            ("schedule reopened, rerun", "rerun", 200, True, None, "active"),
            ("schedule reopened, send", "batch_jobs", 400, True, None, "active"),
            ("paused schedule, rerun", "rerun", 200, True, None, "paused"),
        ]
    )
    def test_a_retry_leaves_the_broadcast_archived(
        self,
        _name: str,
        endpoint: str,
        status_code: int,
        archived_as_sent: bool,
        actions: list[dict] | None,
        schedule_status: str | None = None,
    ) -> None:
        flow, _job = self._archived_broadcast(archived_as_sent=archived_as_sent, actions=actions)
        if schedule_status is not None:
            HogFlowSchedule.objects.create(
                team=self.team,
                hog_flow=flow,
                rrule="FREQ=WEEKLY;COUNT=3",
                starts_at=timezone.now(),
                status=schedule_status,
            )

        response, enqueue = self._retry(flow, endpoint)

        assert response.status_code == status_code, response.json()
        flow.refresh_from_db()
        assert flow.status == HogFlow.State.ARCHIVED
        enqueue.assert_not_called()
        assert HogFlowBatchJob.objects.filter(hog_flow=flow).count() == 1
