import re
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import time_machine
import unittest.mock
from posthog.test.base import APIBaseTest

from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

import jwt
import requests
import responses
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError
from urllib3 import HTTPConnectionPool
from urllib3.connection import HTTPConnection
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from posthog.constants import AvailableFeature
from posthog.jwt import PosthogJwtAudience
from posthog.models import User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.settings import CDP_API_URL

from products.access_control.backend.models.access_control import AccessControl
from products.experiments.backend.facade.experiments import get_experiment
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.models.hog_flow_schedule import HogFlowSchedule
from products.workflows.backend.presentation.views.hog_flow import (
    HOG_FLOW_RUN_IDEMPOTENCY_IN_PROGRESS,
    _hog_flow_run_idempotency_cache_key,
)
from products.workflows.backend.services.hog_flow_schedules import update_schedule
from products.workflows.backend.services.hog_flow_writes import save_validated_workflow
from products.workflows.backend.utils.rrule_utils import compute_next_occurrences

BATCH_AUDIENCE = [{"key": "$browser", "type": "person", "value": ["Chrome"], "operator": "exact"}]
BATCH_TRIGGER = {"type": "batch", "filters": {"properties": BATCH_AUDIENCE}}


def _cdp_response(status_code: int) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    return response


SCHEDULE_DATA = {
    "rrule": "FREQ=WEEKLY;INTERVAL=1;BYDAY=MO",
    "starts_at": "2030-01-01T09:00:00Z",
    "timezone": "UTC",
}


class TestHogFlowScheduleAPI(APIBaseTest):
    def _create_batch_workflow(self, workflow_status="active"):
        payload = {
            "name": "Test Batch Workflow",
            "status": workflow_status,
            "actions": [
                {
                    "id": "trigger_node",
                    "name": "trigger",
                    "type": "trigger",
                    "config": BATCH_TRIGGER,
                }
            ],
        }
        response = self.client.post(f"/api/projects/{self.team.id}/hog_flows", payload)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _schedules_url(self, workflow_id):
        return f"/api/projects/{self.team.id}/hog_flows/{workflow_id}/schedules/"

    def _schedule_detail_url(self, workflow_id, schedule_id):
        return f"/api/projects/{self.team.id}/hog_flows/{workflow_id}/schedules/{schedule_id}/"

    @parameterized.expand(
        [
            ("one_time", "FREQ=DAILY;COUNT=1", status.HTTP_201_CREATED, ["*"]),
            ("recurring", "FREQ=WEEKLY;BYDAY=MO", 400, ["*"]),
            ("a_key_without_experiment_write", "FREQ=DAILY;COUNT=1", 400, ["hog_flow:write", "person:read"]),
        ]
    )
    @unittest.mock.patch("products.workflows.backend.services.ab_tests.feature_enabled_or_false", return_value=True)
    def test_an_ab_test_broadcast_starts_its_experiment_only_on_a_one_time_schedule(
        self, _name, rrule, expected, scopes, _flag
    ):
        arms = [{"key": "control", "weight": 50}, {"key": "test", "weight": 50}]
        workflow = HogFlow.objects.create(
            team=self.team,
            name="Launch",
            status="active",
            origin_product="broadcasts",
            trigger=BATCH_TRIGGER,
            actions=[
                {"id": "trigger_node", "type": "trigger", "config": BATCH_TRIGGER},
                {"id": "ab", "type": "ab_test", "config": {"arms": arms, "metric": "clicks", "mode": "pilot"}},
                {"id": "control_email", "type": "function_email", "config": {}},
                {"id": "test_email", "type": "function_email", "config": {}},
            ],
            edges=[
                {"from": "ab", "to": "control_email", "type": "branch", "index": 0},
                {"from": "ab", "to": "test_email", "type": "branch", "index": 1},
            ],
        )
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="key", user=self.user, secure_value=hash_key_value(key), scopes=scopes)

        response = self.client.post(
            self._schedules_url(workflow.id),
            {**SCHEDULE_DATA, "rrule": rrule},
            format="json",
            headers={"authorization": f"Bearer {key}"},
        )

        assert response.status_code == expected, response.json()
        if expected == status.HTTP_201_CREATED:
            ab_test = HogFlowSchedule.objects.get(hog_flow=workflow).ab_test
            assert ab_test is not None
            assert ab_test["flag_key"] == f"broadcast-ab-{ab_test['batch_job_id']}"
            assert ab_test["mode"] == "pilot" and ab_test["experiment_id"]
            # The scheduled send dispatches with this experiment, so its A/B test can't change under it.
            split = {**workflow.actions[1], "config": {**workflow.actions[1]["config"], "mode": "split"}}
            # The scheduler completes the schedule just before it creates the run, which keeps the test fixed too.
            for claimed in (False, True):
                HogFlowSchedule.objects.filter(hog_flow=workflow).update(status="completed" if claimed else "active")
                with self.assertRaisesMessage(ValidationError, "Delete the scheduled send"):
                    save_validated_workflow(
                        team_id=self.team.id,
                        hog_flow_id=workflow.id,
                        validated_data={"actions": [workflow.actions[0], split, *workflow.actions[2:]]},
                    )
            schedule_id = HogFlowSchedule.objects.get(hog_flow=workflow).id
            assert self.client.delete(self._schedule_detail_url(workflow.id, schedule_id)).status_code == 204
            experiment = get_experiment(team=self.team, experiment_id=ab_test["experiment_id"])
            assert experiment is not None and experiment.end_date is not None
        else:
            assert not HogFlowSchedule.objects.filter(hog_flow=workflow).exists()

    @parameterized.expand([("can_view_recordings", "viewer", status.HTTP_201_CREATED), ("cannot", "none", 403)])
    def test_scheduling_a_replay_vision_step_needs_the_callers_recording_access(
        self, _name, recording_access, expected
    ):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(team=self.team, resource="session_recording", access_level=recording_access)
        workflow = HogFlow.objects.create(
            team=self.team,
            name="Scheduled scan",
            status="active",
            trigger={"type": "schedule"},
            actions=[
                {
                    "id": "vision",
                    "name": "vision",
                    "type": "function",
                    "config": {"template_id": "template-posthog-replay-vision", "inputs": {}},
                }
            ],
        )

        response = self.client.post(
            self._schedules_url(workflow.id), {**SCHEDULE_DATA, "variables": {"session": "s1"}}, format="json"
        )

        assert response.status_code == expected, response.json()

    def test_create_schedule(self):
        workflow = self._create_batch_workflow()
        response = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["rrule"] == "FREQ=WEEKLY;INTERVAL=1;BYDAY=MO"

    def test_list_schedules(self):
        workflow = self._create_batch_workflow()
        self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        self.client.post(self._schedules_url(workflow["id"]), {**SCHEDULE_DATA, "rrule": "FREQ=DAILY;INTERVAL=1"})

        response = self.client.get(self._schedules_url(workflow["id"]))
        assert response.status_code == status.HTTP_200_OK
        # Oldest first, the order the workflow response embeds them in, so both screens call the
        # same schedule the first one.
        assert [schedule["rrule"] for schedule in response.json()] == [
            SCHEDULE_DATA["rrule"],
            "FREQ=DAILY;INTERVAL=1",
        ]

    def test_update_schedule(self):
        workflow = self._create_batch_workflow()
        create_response = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        schedule_id = create_response.json()["id"]

        response = self.client.patch(
            self._schedule_detail_url(workflow["id"], schedule_id),
            {"rrule": "FREQ=MONTHLY;BYMONTHDAY=1"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["rrule"] == "FREQ=MONTHLY;BYMONTHDAY=1"

    def test_update_schedule_resets_next_run_at(self):
        workflow = self._create_batch_workflow()
        create_response = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        schedule_id = create_response.json()["id"]

        schedule = HogFlowSchedule.objects.get(id=schedule_id)
        schedule.next_run_at = timezone.now() + timedelta(days=30)
        schedule.save(update_fields=["next_run_at"])

        response = self.client.patch(
            self._schedule_detail_url(workflow["id"], schedule_id),
            {"rrule": "FREQ=MONTHLY;BYMONTHDAY=1"},
        )
        assert response.status_code == status.HTTP_200_OK
        schedule.refresh_from_db()
        assert schedule.next_run_at is None

    def test_update_schedule_variables_preserves_next_run_at(self):
        workflow = self._create_batch_workflow()
        create_response = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        schedule_id = create_response.json()["id"]

        schedule = HogFlowSchedule.objects.get(id=schedule_id)
        expected_next_run = timezone.now() + timedelta(days=30)
        schedule.next_run_at = expected_next_run
        schedule.save(update_fields=["next_run_at"])

        response = self.client.patch(
            self._schedule_detail_url(workflow["id"], schedule_id),
            {"variables": {"key": "value"}},
        )
        assert response.status_code == status.HTTP_200_OK
        schedule.refresh_from_db()
        assert schedule.next_run_at == expected_next_run

    def test_update_completed_schedule_reactivates(self):
        workflow = self._create_batch_workflow()
        create_response = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        schedule_id = create_response.json()["id"]

        schedule = HogFlowSchedule.objects.get(id=schedule_id)
        schedule.status = "completed"
        schedule.save(update_fields=["status"])

        response = self.client.patch(
            self._schedule_detail_url(workflow["id"], schedule_id),
            {"rrule": "FREQ=MONTHLY;BYMONTHDAY=1"},
        )
        assert response.status_code == status.HTTP_200_OK
        schedule.refresh_from_db()
        assert schedule.status == "active"

    def test_update_paused_schedule_stays_paused(self):
        workflow = self._create_batch_workflow()
        create_response = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        schedule_id = create_response.json()["id"]

        schedule = HogFlowSchedule.objects.get(id=schedule_id)
        schedule.status = "paused"
        schedule.save(update_fields=["status"])

        response = self.client.patch(
            self._schedule_detail_url(workflow["id"], schedule_id),
            {"rrule": "FREQ=MONTHLY;BYMONTHDAY=1"},
        )
        assert response.status_code == status.HTTP_200_OK
        schedule.refresh_from_db()
        assert schedule.status == "paused"
        assert schedule.next_run_at is None

    def test_workflow_get_includes_nested_schedules(self):
        workflow = self._create_batch_workflow()
        self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)

        response = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{workflow['id']}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "schedules" in data
        assert len(data["schedules"]) == 1
        assert data["schedules"][0]["rrule"] == SCHEDULE_DATA["rrule"]
        assert data["schedules"][0]["status"] == "active"

    def test_workflow_get_includes_empty_schedules_when_none(self):
        workflow = self._create_batch_workflow()

        response = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{workflow['id']}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["schedules"] == []

    @parameterized.expand(
        [
            ("moving the start", {"starts_at": "2030-01-02T09:00:00Z"}, "changed"),
            ("changing the repeat rule", {"rrule": "FREQ=WEEKLY;INTERVAL=1;BYDAY=TU"}, "changed"),
            ("changing only the variables", {"variables": {"key": "value"}}, None),
        ]
    )
    def test_update_schedule_logs_changes_to_the_send_times(self, _name, payload, expected_action):
        workflow = self._create_batch_workflow()
        schedule_id = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA).json()["id"]
        logged_before = ActivityLog.objects.filter(scope="HogFlow", item_id=workflow["id"]).count()

        response = self.client.patch(self._schedule_detail_url(workflow["id"], schedule_id), payload)

        assert response.status_code == status.HTTP_200_OK
        entries = list(ActivityLog.objects.filter(scope="HogFlow", item_id=workflow["id"]).order_by("created_at"))
        new_changes = [(entry.detail or {})["changes"][0] for entry in entries[logged_before:]]
        if expected_action is None:
            assert new_changes == []
        else:
            assert [(change["field"], change["action"]) for change in new_changes] == [("schedule", expected_action)]
            assert new_changes[0]["before"]["starts_at"] == "2030-01-01T09:00:00+00:00"
            assert new_changes[0]["after"] == {
                "rrule": payload.get("rrule", SCHEDULE_DATA["rrule"]),
                "starts_at": payload.get("starts_at", SCHEDULE_DATA["starts_at"]).replace("Z", "+00:00"),
                "timezone": "UTC",
            }

    def test_creating_and_deleting_a_schedule_logs_both(self):
        workflow = self._create_batch_workflow()
        schedule_id = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA).json()["id"]
        self.client.delete(self._schedule_detail_url(workflow["id"], schedule_id))

        entries = ActivityLog.objects.filter(scope="HogFlow", item_id=workflow["id"], activity="updated")
        changes = [(entry.detail or {})["changes"][0] for entry in entries.order_by("created_at")]
        assert [(change["field"], change["action"]) for change in changes] == [
            ("schedule", "created"),
            ("schedule", "deleted"),
        ]

    def test_delete_schedule(self):
        workflow = self._create_batch_workflow()
        create_response = self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        schedule_id = create_response.json()["id"]

        response = self.client.delete(self._schedule_detail_url(workflow["id"], schedule_id))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert HogFlowSchedule.objects.filter(id=schedule_id).count() == 0

    @parameterized.expand([("unknown_id", "00000000-0000-0000-0000-000000000000"), ("malformed_id", "not-a-uuid")])
    def test_delete_nonexistent_schedule_returns_404(self, _name: str, schedule_id: str):
        workflow = self._create_batch_workflow()
        response = self.client.delete(self._schedule_detail_url(workflow["id"], schedule_id))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_multiple_schedules_per_workflow(self):
        workflow = self._create_batch_workflow()
        self.client.post(self._schedules_url(workflow["id"]), SCHEDULE_DATA)
        self.client.post(self._schedules_url(workflow["id"]), {**SCHEDULE_DATA, "rrule": "FREQ=DAILY;INTERVAL=1"})

        schedules = HogFlowSchedule.objects.filter(hog_flow_id=workflow["id"])
        assert schedules.count() == 2

    def test_rejects_invalid_rrule(self):
        workflow = self._create_batch_workflow()
        response = self.client.post(self._schedules_url(workflow["id"]), {**SCHEDULE_DATA, "rrule": "INVALID"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("FREQ=MINUTELY;INTERVAL=1",),
            ("FREQ=SECONDLY;INTERVAL=1",),
        ]
    )
    def test_rejects_too_frequent_schedules(self, rrule_str):
        workflow = self._create_batch_workflow()
        response = self.client.post(self._schedules_url(workflow["id"]), {**SCHEDULE_DATA, "rrule": rrule_str})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_accepts_hourly_schedule(self):
        workflow = self._create_batch_workflow()
        response = self.client.post(
            self._schedules_url(workflow["id"]), {**SCHEDULE_DATA, "rrule": "FREQ=HOURLY;INTERVAL=1"}
        )
        assert response.status_code == status.HTTP_201_CREATED

    def test_rejects_exhausted_schedule(self):
        workflow = self._create_batch_workflow()
        response = self.client.post(
            self._schedules_url(workflow["id"]),
            {**SCHEDULE_DATA, "rrule": "FREQ=DAILY;COUNT=1", "starts_at": "2020-01-01T09:00:00Z"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_schedule_with_variable_overrides(self):
        workflow = self._create_batch_workflow()
        response = self.client.post(
            self._schedules_url(workflow["id"]),
            {**SCHEDULE_DATA, "variables": {"greeting": "Hello", "count": 5}},
        )
        assert response.status_code == status.HTTP_201_CREATED

        schedule = HogFlowSchedule.objects.get(id=response.json()["id"])
        assert schedule.variables == {"greeting": "Hello", "count": 5}

    def test_schedule_with_non_default_timezone(self):
        workflow = self._create_batch_workflow()
        response = self.client.post(self._schedules_url(workflow["id"]), {**SCHEDULE_DATA, "timezone": "US/Eastern"})
        assert response.status_code == status.HTTP_201_CREATED

        schedule = HogFlowSchedule.objects.get(id=response.json()["id"])
        assert schedule.timezone == "US/Eastern"


@override_settings(INTERNAL_API_SECRET="test-secret")
@unittest.mock.patch(
    "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
)
class TestProcessDueSchedules(APIBaseTest):
    INTERNAL_URL = "/api/internal/hog_flows/process_due_schedules"

    def _create_workflow_with_schedule(self, next_run_at=None, rrule="FREQ=HOURLY;INTERVAL=1", starts_at=None):
        hog_flow = HogFlow.objects.create(
            team=self.team,
            name="Test Workflow",
            status="active",
            trigger=BATCH_TRIGGER,
            actions=[],
            variables=[{"key": "greeting", "default": "Hello"}],
        )
        schedule = HogFlowSchedule.objects.create(
            team=self.team,
            hog_flow=hog_flow,
            rrule=rrule,
            starts_at=starts_at or datetime(2026, 1, 1, 9, 0, 0, tzinfo=UTC),
            timezone="UTC",
            status="active",
            next_run_at=next_run_at,
        )
        return hog_flow, schedule

    def _post(self):
        return self.client.post(
            self.INTERNAL_URL, content_type="application/json", headers={"x-internal-api-secret": "test-secret"}
        )

    def test_due_schedule_is_processed_and_next_run_at_advanced(self, mock_dispatch):
        hog_flow, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        response = self._post()
        assert response.status_code == 200

        data = response.json()
        assert len(data["processed"]) == 1
        assert str(schedule.id) in data["processed"]

        schedule.refresh_from_db()
        assert schedule.next_run_at is not None
        assert schedule.next_run_at > datetime(2020, 1, 1, tzinfo=UTC)

    def test_due_schedule_creates_batch_job(self, mock_dispatch):
        hog_flow, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        response = self._post()
        assert response.status_code == 200
        assert len(response.json()["processed"]) == 1

        batch_job = HogFlowBatchJob.objects.filter(hog_flow=hog_flow).first()
        assert batch_job is not None
        assert batch_job.status == "queued"
        assert batch_job.variables == {"greeting": "Hello"}
        mock_dispatch.assert_called_once()

    @parameterized.expand([("one_time_with_its_experiment", True), ("recurring_without_one", False)])
    def test_an_ab_test_broadcast_schedule_dispatches_only_with_its_experiment(
        self, mock_dispatch, _name, scheduled_test
    ):
        hog_flow, schedule = self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))
        hog_flow.origin_product = "broadcasts"
        hog_flow.actions = [{"id": "ab", "type": "ab_test", "config": {"metric": "clicks"}}]
        hog_flow.save()
        run_id = uuid.uuid4()
        ab_test = {"mode": "pilot", "flag_key": f"broadcast-ab-{run_id}", "experiment_id": 1}
        if scheduled_test:
            schedule.ab_test = {**ab_test, "batch_job_id": str(run_id)}
            schedule.save()

        self._post()

        schedule.refresh_from_db()
        jobs = list(HogFlowBatchJob.objects.filter(hog_flow=hog_flow))
        if scheduled_test:
            assert [(job.id, job.ab_test) for job in jobs] == [(run_id, ab_test)]
        else:
            assert jobs == [] and schedule.status == "paused"

    def test_a_one_time_ab_test_send_retries_on_its_reserved_run_after_a_refused_dispatch(self, mock_dispatch):
        mock_dispatch.return_value = _cdp_response(400)
        hog_flow, schedule = self._create_workflow_with_schedule(
            next_run_at=timezone.now() - timedelta(minutes=5), rrule="FREQ=DAILY;COUNT=1"
        )
        hog_flow.origin_product = "broadcasts"
        hog_flow.actions = [{"id": "ab", "type": "ab_test", "config": {"metric": "clicks"}}]
        hog_flow.save()
        run_id = uuid.uuid4()
        schedule.ab_test = {
            "mode": "split",
            "flag_key": "broadcast-ab",
            "experiment_id": 1,
            "batch_job_id": str(run_id),
        }
        schedule.save()
        assert self._post().json()["failed"] == [str(schedule.id)]

        mock_dispatch.return_value = _cdp_response(200)

        assert self._post().json()["processed"] == [str(schedule.id)]
        assert HogFlowBatchJob.objects.get(id=run_id).status == "queued"
        # Moving the sent schedule would dispatch its run id again, so it is refused while another send waits.
        HogFlowBatchJob.objects.filter(id=run_id).update(status="completed")
        HogFlowSchedule.objects.create(
            team=self.team, hog_flow=hog_flow, rrule="FREQ=HOURLY", starts_at=timezone.now(), timezone="UTC"
        )
        with self.assertRaisesMessage(ValidationError, "already went out"):
            update_schedule(
                team_id=self.team.id,
                hog_flow_id=hog_flow.id,
                schedule_id=schedule.id,
                fields={"starts_at": timezone.now() + timedelta(days=1)},
                user_id=self.user.id,
            )

    def test_due_schedule_keeps_the_batch_job_when_dispatch_times_out(self, mock_dispatch):
        mock_dispatch.side_effect = requests.ReadTimeout()
        hog_flow, schedule = self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))

        response = self._post()

        assert response.json()["failed"] == [str(schedule.id)]
        # The resolver may have been queued before the timeout, so the run and the cap that locks the rate limit stay.
        batch_job = HogFlowBatchJob.objects.get(hog_flow=hog_flow)
        assert batch_job.max_audience_size == mock_dispatch.call_args.kwargs["max_audience_size"]

    @parameterized.expand(
        [
            ("rejected", {"return_value": _cdp_response(400)}, True),
            ("never_connected", {"side_effect": requests.ConnectTimeout()}, True),
            ("failed_after_the_enqueue", {"return_value": _cdp_response(500)}, False),
            ("timed_out_after_sending", {"side_effect": requests.ReadTimeout()}, False),
        ]
    )
    def test_failed_batch_dispatch_stays_due_only_when_it_queued_nothing(
        self, mock_dispatch, _name, cdp_reply, stays_due
    ):
        mock_dispatch.configure_mock(**cdp_reply)
        claimed_run_at = timezone.now() - timedelta(minutes=5)
        _, schedule = self._create_workflow_with_schedule(next_run_at=claimed_run_at)

        assert self._post().json()["failed"] == [str(schedule.id)]

        schedule.refresh_from_db()
        assert schedule.status == "active"
        assert (schedule.next_run_at == claimed_run_at) == stays_due

    def test_rejected_batch_dispatch_gives_up_on_a_run_past_its_retry_window(self, mock_dispatch):
        mock_dispatch.side_effect = requests.ConnectTimeout()
        claimed_run_at = timezone.now() - timedelta(hours=2)
        _, schedule = self._create_workflow_with_schedule(next_run_at=claimed_run_at)

        self._post()

        schedule.refresh_from_db()
        assert schedule.next_run_at > claimed_run_at

    def test_workflow_stopped_after_the_status_check_creates_no_batch_job(self, mock_dispatch):
        hog_flow, _ = self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))
        real_compute = compute_next_occurrences

        def stop_then_compute(*args, **kwargs):
            HogFlow.objects.filter(id=hog_flow.id).update(status="draft")
            return real_compute(*args, **kwargs)

        with unittest.mock.patch(
            "products.workflows.backend.services.hog_flow_schedules.compute_next_occurrences",
            side_effect=stop_then_compute,
        ):
            response = self._post()

        assert response.status_code == 200
        assert response.json()["processed"] == []
        assert not HogFlowBatchJob.objects.filter(hog_flow=hog_flow).exists()
        mock_dispatch.assert_not_called()

    def test_inactive_workflow_clears_next_run_at(self, mock_dispatch):
        hog_flow, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        hog_flow.status = "draft"
        hog_flow.save()

        response = self._post()
        assert response.status_code == 200
        assert len(response.json()["processed"]) == 0

        schedule.refresh_from_db()
        assert schedule.next_run_at is None

    def test_uninitialized_schedule_gets_next_run_at(self, mock_dispatch):
        _, schedule = self._create_workflow_with_schedule(next_run_at=None)
        response = self._post()
        assert response.status_code == 200
        assert str(schedule.id) in response.json()["initialized"]

        schedule.refresh_from_db()
        assert schedule.next_run_at is not None

    def test_exhausted_rrule_marks_schedule_completed(self, mock_dispatch):
        _, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
            starts_at=datetime(2019, 12, 31, tzinfo=UTC),
            rrule="FREQ=DAILY;COUNT=1",
        )
        response = self._post()
        assert response.status_code == 200

        schedule.refresh_from_db()
        assert schedule.status == "completed"
        assert schedule.next_run_at is None

    def test_bad_rrule_appears_in_failed(self, mock_dispatch):
        _, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
            rrule="INVALID_RRULE",
        )
        response = self._post()
        assert response.status_code == 200
        assert str(schedule.id) in response.json()["failed"]
        assert len(response.json()["processed"]) == 0

    def test_no_due_schedules_returns_empty(self, mock_dispatch):
        self._create_workflow_with_schedule(
            next_run_at=datetime(2099, 1, 1, tzinfo=UTC),
        )
        response = self._post()
        assert response.status_code == 200
        assert len(response.json()["processed"]) == 0
        assert len(response.json()["initialized"]) == 0
        assert len(response.json()["failed"]) == 0

    def test_schedule_with_variable_overrides_resolves_correctly(self, mock_dispatch):
        hog_flow, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        schedule.variables = {"greeting": "Overridden", "extra": "value"}
        schedule.save()

        response = self._post()
        assert response.status_code == 200
        assert len(response.json()["processed"]) == 1

        batch_job = HogFlowBatchJob.objects.filter(hog_flow=hog_flow).first()
        assert batch_job is not None
        assert batch_job.variables["greeting"] == "Overridden"
        assert batch_job.variables["extra"] == "value"

    def test_multiple_due_schedules_processed_independently(self, mock_dispatch):
        self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))
        self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))
        self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
            rrule="INVALID",
        )

        response = self._post()
        assert response.status_code == 200
        assert len(response.json()["processed"]) == 2
        assert len(response.json()["failed"]) == 1

    def test_non_batch_trigger_not_reinitialized(self, mock_dispatch):
        hog_flow, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        hog_flow.trigger = {"type": "event", "filters": {}}
        hog_flow.save()

        # Step 1 clears next_run_at for non-batch workflows
        response = self._post()
        assert response.status_code == 200
        assert len(response.json()["processed"]) == 0

        schedule.refresh_from_db()
        assert schedule.next_run_at is None

        # Step 2 should NOT reinitialize it since trigger is not batch
        response = self._post()
        assert response.status_code == 200
        assert len(response.json()["initialized"]) == 0

        schedule.refresh_from_db()
        assert schedule.next_run_at is None


CDP_POOL = HTTPConnectionPool("localhost")


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class FakeCdpScheduledRuns:
    URL = f"{CDP_API_URL}/api/hog_flows/scheduled_invocations"

    UNCLAIMED = datetime(2020, 1, 1, tzinfo=UTC)
    BATCH_HANDOFF_URL = re.compile(
        rf"{re.escape(CDP_API_URL)}/api/projects/\d+/hog_flows/[^/]+/batch_invocations/[^/]+"
    )

    def __init__(self) -> None:
        self.requests: list[list[dict[str, Any]]] = []
        self.schedules_unclaimed_at_request: list[int] = []
        self.claimed_runs_unsent_at_batch_handoff: list[int] = []
        self.runs_received_at_batch_handoff: list[int] = []
        self.broadcasts_claimed_without_a_job_at_request: list[int] = []
        self.outcome_by_hog_flow: dict[str, str] = {}
        self.status_code = 200
        self.connection_error: requests.RequestException | None = None
        self.on_request: Callable[[], None] | None = None

    @contextmanager
    def installed(self) -> Iterator["FakeCdpScheduledRuns"]:
        with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
            http.add_callback(responses.POST, self.URL, callback=self._answer)
            http.add_callback(responses.POST, self.BATCH_HANDOFF_URL, callback=self._accept_batch_handoff)
            yield self

    def _accept_batch_handoff(self, request: Any) -> tuple[int, dict[str, str], str]:
        claimed_runs = (
            HogFlowSchedule.objects.exclude(hog_flow__trigger__type="batch").exclude(next_run_at=self.UNCLAIMED).count()
        )
        self.claimed_runs_unsent_at_batch_handoff.append(claimed_runs - len(self.received_runs))
        self.runs_received_at_batch_handoff.append(len(self.received_runs))
        return 200, {}, "{}"

    @staticmethod
    def _token_team_ids(authorization: str) -> set[int] | None:
        if not authorization.startswith("Bearer "):
            return None
        try:
            claims = jwt.decode(
                authorization.removeprefix("Bearer "),
                settings.WORKFLOWS_CANCEL_JWT_SECRETS[0],
                audience="posthog:workflows:scheduled_runs",
                algorithms=["HS256"],
            )
        except jwt.InvalidTokenError:
            return None
        if not isinstance(claims["team_ids"], list) or not all(_is_integer(team_id) for team_id in claims["team_ids"]):
            return None
        return set(claims["team_ids"])

    @property
    def received_runs(self) -> list[dict[str, Any]]:
        return [run for request in self.requests for run in request]

    def _answer(self, request: Any) -> tuple[int, dict[str, str], str]:
        if self.connection_error is not None:
            raise self.connection_error
        if self.on_request is not None:
            self.on_request()
        if self.status_code != 200:
            return self.status_code, {}, json.dumps({"error": ["Internal error"]})
        if request.headers.get("Content-Type") != "application/json":
            return 415, {}, json.dumps({"error": "Unsupported media type"})
        runs = json.loads(request.body)["runs"]
        if (
            not isinstance(runs, list)
            or len(runs) > 100
            or not all(
                _is_integer(run["team_id"])
                and isinstance(run["hog_flow_id"], str)
                and isinstance(run["variables"], dict)
                for run in runs
            )
        ):
            return 400, {}, json.dumps({"error": "Invalid scheduled runs"})
        token_team_ids = self._token_team_ids(request.headers.get("Authorization", ""))
        if token_team_ids is None or not {run["team_id"] for run in runs} <= token_team_ids:
            return 401, {}, json.dumps({"error": "Unauthorized: Invalid scheduled runs token"})
        self.requests.append(runs)
        self.schedules_unclaimed_at_request.append(HogFlowSchedule.objects.filter(next_run_at=self.UNCLAIMED).count())
        broadcasts_claimed = (
            HogFlowSchedule.objects.filter(hog_flow__trigger__type="batch").exclude(next_run_at=self.UNCLAIMED).count()
        )
        self.broadcasts_claimed_without_a_job_at_request.append(broadcasts_claimed - HogFlowBatchJob.objects.count())
        results = [{"status": self.outcome_by_hog_flow.get(run["hog_flow_id"], "queued")} for run in runs]
        return 200, {}, json.dumps({"results": results})


@override_settings(INTERNAL_API_SECRET="test-secret")
class TestProcessDueScheduleTriggers(APIBaseTest):
    INTERNAL_URL = "/api/internal/hog_flows/process_due_schedules"

    def setUp(self):
        super().setUp()
        self.cdp = self.enterContext(FakeCdpScheduledRuns().installed())

    def _create_workflow_with_schedule(self, next_run_at=None, rrule="FREQ=HOURLY;INTERVAL=1"):
        hog_flow = HogFlow.objects.create(
            team=self.team,
            name="Test Schedule Workflow",
            status="active",
            trigger={"type": "schedule"},
            actions=[],
            variables=[{"key": "greeting", "default": "Hello"}],
        )
        schedule = HogFlowSchedule.objects.create(
            team=self.team,
            hog_flow=hog_flow,
            rrule=rrule,
            starts_at=datetime(2026, 1, 1, 9, 0, 0, tzinfo=UTC),
            timezone="UTC",
            status="active",
            next_run_at=next_run_at,
        )
        return hog_flow, schedule

    def _post(self):
        return self.client.post(
            self.INTERNAL_URL, content_type="application/json", headers={"x-internal-api-secret": "test-secret"}
        )

    def test_due_schedule_trigger_dispatches_scheduled_invocation(self):
        hog_flow, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        response = self._post()
        assert response.status_code == 200
        assert str(schedule.id) in response.json()["processed"]
        assert self.cdp.received_runs == [
            {"team_id": self.team.id, "hog_flow_id": str(hog_flow.id), "variables": {"greeting": "Hello"}}
        ]

    @parameterized.expand(
        [
            ("by_run_count", 101, {}, [100, 1], [1, 0]),
            ("by_variable_bytes", 2, {"greeting": "x" * (2 * 1024 * 1024 + 1)}, [1, 1], [0, 0]),
        ]
    )
    def test_full_chunks_reach_the_cdp_api_before_the_poll_ends(
        self, _name, schedule_count, variables, request_sizes, unclaimed_at_request
    ):
        schedules = []
        for _ in range(schedule_count):
            _, schedule = self._create_workflow_with_schedule(next_run_at=FakeCdpScheduledRuns.UNCLAIMED)
            schedule.variables = variables
            schedule.save()
            schedules.append(schedule)

        response = self._post()

        assert sorted(response.json()["processed"]) == sorted(str(schedule.id) for schedule in schedules)
        assert [len(request) for request in self.cdp.requests] == request_sizes
        assert self.cdp.schedules_unclaimed_at_request == unclaimed_at_request

    def test_claimed_runs_reach_the_cdp_api_before_a_batch_job_hands_off(self):
        self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))
        batch_flow = HogFlow.objects.create(
            team=self.team, name="Batch Workflow", status="active", trigger=BATCH_TRIGGER, actions=[]
        )
        HogFlowSchedule.objects.create(
            team=self.team,
            hog_flow=batch_flow,
            rrule="FREQ=HOURLY;INTERVAL=1",
            starts_at=datetime(2026, 1, 1, 9, 0, 0, tzinfo=UTC),
            timezone="UTC",
            status="active",
            next_run_at=FakeCdpScheduledRuns.UNCLAIMED,
        )
        self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))
        response = self._post()

        assert len(response.json()["processed"]) == 3
        assert [len(request) for request in self.cdp.requests] == [2]
        assert self.cdp.runs_received_at_batch_handoff == [2]
        assert self.cdp.claimed_runs_unsent_at_batch_handoff == [0]
        assert self.cdp.broadcasts_claimed_without_a_job_at_request == [0]

    def test_schedule_trigger_without_the_signing_key_fails_and_stays_due(self):
        _, schedule = self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))

        with override_settings(WORKFLOWS_CANCEL_JWT_SECRETS=[]):
            response = self._post()

        assert response.json()["failed"] == [str(schedule.id)]
        schedule.refresh_from_db()
        assert schedule.next_run_at == datetime(2020, 1, 1, tzinfo=UTC)
        assert self.cdp.requests == []

    def test_schedule_trigger_advances_next_run_at(self):
        _, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        response = self._post()
        assert response.status_code == 200

        schedule.refresh_from_db()
        assert schedule.next_run_at is not None
        assert schedule.next_run_at > datetime(2020, 1, 1, tzinfo=UTC)

    def test_schedule_trigger_uses_variable_overrides(self):
        _, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        schedule.variables = {"greeting": "Hi there", "extra": "value"}
        schedule.save()

        response = self._post()
        assert response.status_code == 200
        assert [run["variables"] for run in self.cdp.received_runs] == [{"greeting": "Hi there", "extra": "value"}]

    def test_inactive_schedule_trigger_workflow_clears_next_run_at(self):
        hog_flow, schedule = self._create_workflow_with_schedule(
            next_run_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        hog_flow.status = "draft"
        hog_flow.save()

        response = self._post()
        assert response.status_code == 200
        assert len(response.json()["processed"]) == 0

        schedule.refresh_from_db()
        assert schedule.next_run_at is None
        assert self.cdp.requests == []

    def test_uninitialized_schedule_trigger_gets_next_run_at(self):
        _, schedule = self._create_workflow_with_schedule(next_run_at=None)
        response = self._post()
        assert response.status_code == 200
        assert str(schedule.id) in response.json()["initialized"]

        schedule.refresh_from_db()
        assert schedule.next_run_at is not None

    @parameterized.expand(
        [
            ("over_quota_skips_the_run", "quota_limited", "processed", "processed"),
            ("refused_run_fails", "workflow_not_found", "failed", "processed"),
        ]
    )
    def test_cdp_refusal_outcome(self, _name, run_outcome, outcome, neighbour_outcome):
        _, neighbour = self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))
        hog_flow, schedule = self._create_workflow_with_schedule(next_run_at=datetime(2020, 1, 1, tzinfo=UTC))
        self.cdp.outcome_by_hog_flow[str(hog_flow.id)] = run_outcome

        response = self._post()
        assert response.status_code == 200
        expected: dict[str, list[str]] = {"processed": [], "failed": []}
        expected[outcome].append(str(schedule.id))
        expected[neighbour_outcome].append(str(neighbour.id))
        assert {key: sorted(response.json()[key]) for key in expected} == {
            key: sorted(ids) for key, ids in expected.items()
        }
        for due in (neighbour, schedule):
            due.refresh_from_db()
            assert due.next_run_at is not None
            assert due.next_run_at > datetime(2020, 1, 1, tzinfo=UTC)

    @parameterized.expand(
        [
            ("cdp_api_without_the_batch_route", 404, True),
            ("batch_over_the_route_cap", 400, True),
            ("token_from_another_signing_key", 401, True),
            ("cdp_api_without_its_signing_key", 503, True),
            ("queue_insert_may_have_committed", 500, False),
            ("run_over_the_body_limit", 413, False),
            ("last_occurrence_of_the_schedule", 404, True, True),
            ("connection_never_established", requests.ConnectTimeout(), True),
            (
                "connection_refused",
                requests.ConnectionError(
                    MaxRetryError(
                        CDP_POOL,
                        FakeCdpScheduledRuns.URL,
                        NewConnectionError(HTTPConnection("localhost"), "Connection refused"),
                    )
                ),
                True,
            ),
            ("connection_dropped_after_sending", requests.ConnectionError(ProtocolError("Connection aborted.")), False),
            ("response_never_arrived", requests.ReadTimeout(), False),
        ]
    )
    def test_refused_batch_keeps_its_schedules_due_for_the_next_poll(
        self, _name, refusal: int | requests.RequestException, kept_due, last_occurrence=False
    ):
        latest_occurrence = datetime(2026, 1, 5, 12, tzinfo=UTC)
        rrule = "FREQ=HOURLY;INTERVAL=1"
        if last_occurrence:
            rrule += f";UNTIL={latest_occurrence:%Y%m%dT%H%M%SZ}"
        with time_machine.travel(latest_occurrence + timedelta(minutes=59), tick=False):
            schedules = [
                self._create_workflow_with_schedule(next_run_at=latest_occurrence, rrule=rrule)[1] for _ in range(2)
            ]
            schedule_ids = sorted(str(schedule.id) for schedule in schedules)
            if isinstance(refusal, int):
                self.cdp.status_code = refusal
            else:
                self.cdp.connection_error = refusal

            refused = self._post().json()
            self.cdp.status_code = 200
            self.cdp.connection_error = None
            retried = self._post().json()

        assert sorted(refused["failed"]) == schedule_ids
        assert sorted(retried["processed"]) == (schedule_ids if kept_due else [])
        assert sorted(run["hog_flow_id"] for run in self.cdp.received_runs) == (
            sorted(str(schedule.hog_flow_id) for schedule in schedules) if kept_due else []
        )

    def test_refused_run_stays_claimed_when_its_schedule_was_edited_meanwhile(self):
        claimed = datetime(2026, 1, 5, 12, tzinfo=UTC)
        edited_start = claimed + timedelta(hours=1)
        with time_machine.travel(claimed + timedelta(minutes=59), tick=False) as traveller:
            _, schedule = self._create_workflow_with_schedule(next_run_at=claimed)

            def edit_and_reinitialize() -> None:
                traveller.shift(timedelta(seconds=1))
                edited = HogFlowSchedule.objects.get(id=schedule.id)
                edited.starts_at = edited_start
                edited.next_run_at = edited_start
                edited.save()

            self.cdp.on_request = edit_and_reinitialize
            self.cdp.status_code = 503
            self._post()

        schedule.refresh_from_db()
        assert schedule.next_run_at == edited_start


def _worker_response(status_code: int, body: dict[str, Any]) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json; charset=utf-8"
    return response


# Answers the manual run as CdpApi.postHogFlowManualInvocation in nodejs/src/cdp/cdp-api.ts does.
class _ManualRunWorker:
    ROUTE = re.compile(re.escape(CDP_API_URL) + r"/api/projects/(\d+)/hog_flows/([^/]+)/manual_invocations")

    def __init__(self, signing_keys: list[str] | None = None, refusal: tuple[int, str] | None = None) -> None:
        self.signing_keys = signing_keys if signing_keys is not None else list(settings.WORKFLOWS_CANCEL_JWT_SECRETS)
        self.refusal = refusal
        self.runs: dict[str, dict[str, Any]] = {}

    def post(self, url: str, json: Any = None, headers: dict[str, str] | None = None, **_: Any) -> requests.Response:
        route = self.ROUTE.fullmatch(url)
        if not route:
            return _worker_response(404, {"error": "Not found"})
        team_id, hog_flow_id = int(route.group(1)), route.group(2)
        body = json if isinstance(json, dict) else {}
        claims = self._verified_claims((headers or {}).get("Authorization", ""))
        if (
            claims is None
            or claims.get("team_id") != team_id
            or claims.get("hog_flow_id") != hog_flow_id
            or claims.get("user_id") != body.get("user_id")
        ):
            return _worker_response(401, {"error": "Unauthorized: Invalid manual run token"})
        user_id, variables = body.get("user_id"), body.get("variables", {})
        if not isinstance(user_id, str) or not user_id:
            return _worker_response(400, {"error": "user_id is required"})
        if not isinstance(variables, dict):
            return _worker_response(400, {"error": "variables must be an object"})
        if self.refusal:
            refusal_status, message = self.refusal
            return _worker_response(refusal_status, {"error": message})
        invocation_id = str(uuid.uuid4())
        self.runs[invocation_id] = {
            "team_id": team_id,
            "hog_flow_id": hog_flow_id,
            "user_id": user_id,
            "variables": variables,
        }
        return _worker_response(200, {"status": "queued", "invocation_id": invocation_id})

    def _verified_claims(self, authorization: str) -> dict[str, Any] | None:
        if not authorization.startswith("Bearer "):
            return None
        for key in self.signing_keys:
            try:
                return jwt.decode(
                    authorization[len("Bearer ") :],
                    key,
                    algorithms=["HS256"],
                    audience=PosthogJwtAudience.WORKFLOWS_MANUAL_RUN.value,
                    leeway=30,
                )
            except jwt.PyJWTError:
                continue
        return None


@unittest.mock.patch("products.workflows.backend.presentation.views.hog_flow.create_hog_flow_scheduled_invocation")
class TestHogFlowRun(APIBaseTest):
    def _create_workflow(self, workflow_status="active", trigger_type="schedule", variables=None):
        return HogFlow.objects.create(
            team=self.team,
            name="Test Run Workflow",
            status=workflow_status,
            trigger={"type": trigger_type},
            actions=[],
            variables=variables or [],
        )

    def _run_url(self, workflow_id):
        return f"/api/projects/{self.team.id}/hog_flows/{workflow_id}/run/"

    def _mock_success(self, mock_invocation, invocation_id="abc-123"):
        mock_response = unittest.mock.MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"status": "queued", "invocation_id": invocation_id}
        # Clear a prior side_effect (e.g. from a failure simulated earlier in the same test) —
        # Mock prioritizes side_effect over return_value, so a stale one would keep raising.
        mock_invocation.side_effect = None
        mock_invocation.return_value = mock_response

    def test_run_queues_invocation(self, mock_invocation):
        self._mock_success(mock_invocation)
        workflow = self._create_workflow()

        response = self.client.post(self._run_url(workflow.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "queued", "invocation_id": "abc-123"}
        mock_invocation.assert_called_once_with(team_id=self.team.id, hog_flow_id=str(workflow.id), variables={})

    def test_run_merges_variable_defaults_and_overrides(self, mock_invocation):
        # Guards the same variable-resolution contract the scheduler applies in
        # internal_process_due_schedules: run-now must not silently drop a workflow's default
        # variables just because the caller only wants to override one of them.
        self._mock_success(mock_invocation)
        workflow = self._create_workflow(
            variables=[{"key": "greeting", "default": "Hello"}, {"key": "name", "default": "World"}]
        )

        response = self.client.post(self._run_url(workflow.id), {"variables": {"name": "Overridden"}}, format="json")

        assert response.status_code == status.HTTP_200_OK
        mock_invocation.assert_called_once_with(
            team_id=self.team.id,
            hog_flow_id=str(workflow.id),
            variables={"greeting": "Hello", "name": "Overridden"},
        )

    def _run_replay_vision_workflow(self, mock_invocation, recording_access):
        self._mock_success(mock_invocation)
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(team=self.team, resource="session_recording", access_level=recording_access)
        workflow = self._create_workflow()
        workflow.actions = [
            {
                "id": "vision",
                "name": "vision",
                "type": "function",
                "config": {"template_id": "template-posthog-replay-vision", "inputs": {}},
            }
        ]
        workflow.save()
        return self.client.post(self._run_url(workflow.id), {"variables": {"session": "s1"}}, format="json")

    def test_run_with_a_replay_vision_step_runs_for_a_caller_who_can_view_recordings(self, mock_invocation):
        response = self._run_replay_vision_workflow(mock_invocation, "viewer")

        assert response.status_code == status.HTTP_200_OK, response.json()
        mock_invocation.assert_called_once()

    def test_run_with_a_replay_vision_step_is_refused_without_the_callers_recording_access(self, mock_invocation):
        response = self._run_replay_vision_workflow(mock_invocation, "none")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        mock_invocation.assert_not_called()

    def _start_manual_run_worker(
        self, signing_keys: list[str] | None = None, refusal: tuple[int, str] | None = None
    ) -> _ManualRunWorker:
        worker = _ManualRunWorker(signing_keys=signing_keys, refusal=refusal)
        transport = unittest.mock.patch("posthog.plugins.plugin_server_api.internal_requests.post", worker.post)
        transport.start()
        self.addCleanup(transport.stop)
        return worker

    def test_run_starts_a_manual_trigger_for_the_calling_user(self, _mock_scheduled_invocation):
        worker = self._start_manual_run_worker()
        workflow = self._create_workflow(trigger_type="manual", variables=[{"key": "greeting", "default": "Hello"}])

        response = self.client.post(self._run_url(workflow.id), {"variables": {"name": "Ada"}}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        [invocation_id] = worker.runs
        assert response.json() == {"status": "queued", "invocation_id": invocation_id}
        assert worker.runs[invocation_id] == {
            "team_id": self.team.id,
            "hog_flow_id": str(workflow.id),
            "user_id": self.user.email,
            "variables": {"greeting": "Hello", "name": "Ada"},
        }

    @unittest.mock.patch("products.workflows.backend.presentation.views.hog_flow.create_hog_flow_manual_invocation")
    def test_run_refuses_a_manual_trigger_for_a_workflows_viewer(self, mock_manual_invocation, mock_invocation):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(team=self.team, resource="hog_flow", access_level="viewer")
        workflow = self._create_workflow(trigger_type="manual")

        response = self.client.post(self._run_url(workflow.id))

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        mock_manual_invocation.assert_not_called()

    @parameterized.expand(
        [
            (
                "token_rejected",
                {"signing_keys": ["a-key-the-web-tier-does-not-hold"]},
                502,
                "The workflow engine refused the call.",
            ),
            (
                "template_refused",
                {"refusal": (422, "The trigger refused the run (400): bad input")},
                422,
                "The trigger refused the run (400): bad input",
            ),
            ("disabled", {"refusal": (429, "Disabled")}, 429, "This workflow was disabled"),
            (
                "no_run_started",
                {"refusal": (500, "The trigger did not start a run. Check the workflow logs.")},
                502,
                "The trigger did not start a run.",
            ),
        ]
    )
    def test_run_reports_a_refused_manual_trigger_as_a_message(
        self, _mock_scheduled_invocation, _name, worker_setup, expected_status, expected_detail
    ):
        self._start_manual_run_worker(**worker_setup)
        workflow = self._create_workflow(trigger_type="manual")

        response = self.client.post(self._run_url(workflow.id))

        assert response.status_code == expected_status
        assert response.json()["detail"].startswith(expected_detail)

    @override_settings(WORKFLOWS_CANCEL_JWT_SECRETS=[])
    @unittest.mock.patch("products.workflows.backend.presentation.views.hog_flow.create_hog_flow_manual_invocation")
    def test_run_refuses_a_manual_trigger_when_its_signing_key_is_unset(self, mock_manual_invocation, mock_invocation):
        workflow = self._create_workflow(trigger_type="manual")

        responses = [self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="retry-me") for _ in range(2)]

        assert [r.status_code for r in responses] == [503, 503]
        mock_manual_invocation.assert_not_called()

    def test_run_rejects_non_schedule_trigger(self, mock_invocation):
        workflow = self._create_workflow(trigger_type="batch")

        response = self.client.post(self._run_url(workflow.id))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_invocation.assert_not_called()

    def test_run_rejects_inactive_workflow(self, mock_invocation):
        workflow = self._create_workflow(workflow_status="draft")

        response = self.client.post(self._run_url(workflow.id))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_invocation.assert_not_called()

    @parameterized.expand(
        [
            ("engine_error", 502, {"error": "bad gateway"}),
            ("over_quota", 429, {"error": "The project is over its workflow quota"}),
        ]
    )
    def test_run_surfaces_cdp_error(self, mock_invocation, _name, status_code, body):
        mock_invocation.return_value = _worker_response(status_code, body)
        workflow = self._create_workflow()

        response = self.client.post(self._run_url(workflow.id))

        assert response.status_code == status_code
        assert response.json() == {"detail": body["error"]}

    def test_run_accepts_null_variable_override(self, mock_invocation):
        # A null override must reach dispatch as None, not be rejected by the child field —
        # matches the schedule path, which stores raw JSON and applies no such restriction.
        self._mock_success(mock_invocation)
        workflow = self._create_workflow(variables=[{"key": "greeting", "default": "Hello"}])

        response = self.client.post(self._run_url(workflow.id), {"variables": {"greeting": None}}, format="json")

        assert response.status_code == status.HTTP_200_OK
        mock_invocation.assert_called_once_with(
            team_id=self.team.id, hog_flow_id=str(workflow.id), variables={"greeting": None}
        )

    def test_run_rejects_oversized_variable_overrides(self, mock_invocation):
        workflow = self._create_workflow()

        response = self.client.post(self._run_url(workflow.id), {"variables": {"blob": "x" * 6000}}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_invocation.assert_not_called()

    def test_run_wraps_connection_error_as_502(self, mock_invocation):
        mock_invocation.side_effect = requests.ConnectionError("boom")
        workflow = self._create_workflow()

        response = self.client.post(self._run_url(workflow.id))

        assert response.status_code == 502

    def test_run_read_timeout_keeps_idempotency_reservation(self, mock_invocation):
        # CDP may already have queued the invocation when the read times out, so a retry
        # under the same key must not dispatch a second one — it should see the reservation
        # still held and get a 409, not a fresh call to CDP.
        mock_invocation.side_effect = requests.exceptions.ReadTimeout("boom")
        workflow = self._create_workflow()

        first = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="timeout-key")
        assert first.status_code == 504

        second = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="timeout-key")
        assert second.status_code == 409
        mock_invocation.assert_called_once()

    def test_run_connection_error_releases_idempotency_reservation(self, mock_invocation):
        # Unlike a read timeout, a connection error means CDP never saw the request, so a
        # retry under the same key must be free to dispatch.
        mock_invocation.side_effect = requests.ConnectionError("boom")
        workflow = self._create_workflow()

        failed = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="conn-error-key")
        assert failed.status_code == 502

        self._mock_success(mock_invocation)
        retried = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="conn-error-key")
        assert retried.status_code == status.HTTP_200_OK
        assert mock_invocation.call_count == 2

    def test_run_with_idempotency_key_dispatches_once(self, mock_invocation):
        self._mock_success(mock_invocation)
        workflow = self._create_workflow()

        first = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="retry-key-1")
        second = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="retry-key-1")

        assert first.status_code == status.HTTP_200_OK
        assert second.status_code == status.HTTP_200_OK
        assert second.json() == first.json()
        mock_invocation.assert_called_once()

    def test_run_with_different_idempotency_keys_dispatches_twice(self, mock_invocation):
        self._mock_success(mock_invocation)
        workflow = self._create_workflow()

        self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="retry-key-a")
        self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="retry-key-b")

        assert mock_invocation.call_count == 2

    def test_run_rejects_concurrent_call_with_same_idempotency_key(self, mock_invocation):
        # Simulates a request already in flight: the reservation is in place, but the first
        # call hasn't stored a result yet.
        self._mock_success(mock_invocation)
        workflow = self._create_workflow()

        cache_key = _hog_flow_run_idempotency_cache_key(self.team.id, str(workflow.id), "in-flight-key")
        cache.set(cache_key, HOG_FLOW_RUN_IDEMPOTENCY_IN_PROGRESS, timeout=60)
        self.addCleanup(cache.delete, cache_key)

        response = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="in-flight-key")

        assert response.status_code == 409
        mock_invocation.assert_not_called()

    def test_run_releases_idempotency_reservation_on_cdp_error(self, mock_invocation):
        # A failed first attempt must not permanently block retries under the same key.
        mock_response = unittest.mock.MagicMock()
        mock_response.status_code = 502
        mock_response.text = "bad gateway"
        mock_invocation.return_value = mock_response
        workflow = self._create_workflow()

        failed = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="retry-key-2")
        assert failed.status_code == 502

        self._mock_success(mock_invocation)
        retried = self.client.post(self._run_url(workflow.id), HTTP_IDEMPOTENCY_KEY="retry-key-2")

        assert retried.status_code == status.HTTP_200_OK
        assert mock_invocation.call_count == 2


def _email_step(category_type=None, to=None):
    config = {
        "template_id": "template-email",
        "inputs": {"email": {"value": {"to": {"email": to}, "html": "<p>Hi</p>"}}},
    }
    if category_type:
        config.update(message_category_id="category-1", message_category_type=category_type)
    return {"id": "email", "name": "email", "type": "function_email", "config": config}


class TestSendCalendarAPI(APIBaseTest):
    RANGE_START = datetime(2030, 3, 1, tzinfo=UTC)
    RANGE_END = datetime(2030, 4, 12, tzinfo=UTC)

    def _flow(self, name, *, trigger=BATCH_TRIGGER, email=None, flow_status="active", origin_product=None):
        hog_flow = HogFlow.objects.create(
            team=self.team,
            name=name,
            status=flow_status,
            origin_product=origin_product,
            trigger=trigger,
            actions=[email] if email else [],
        )
        HogFlowSchedule.objects.create(
            team=self.team,
            hog_flow=hog_flow,
            rrule="FREQ=WEEKLY;BYDAY=MO",
            starts_at=self.RANGE_START,
            timezone="UTC",
            status="active",
        )
        return hog_flow

    def _run(self, hog_flow, created_at):
        # bulk_create skips the signal that dispatches the run to the plugin server.
        [job] = HogFlowBatchJob.objects.bulk_create(
            [HogFlowBatchJob(team=self.team, hog_flow=hog_flow, status="completed")]
        )
        HogFlowBatchJob.objects.filter(id=job.id).update(created_at=created_at)
        return str(job.id)

    def _get(self, start=None, end=None, ids=None):
        params = {"start": (start or self.RANGE_START).isoformat(), "end": (end or self.RANGE_END).isoformat()}
        if ids is not None:
            params["ids"] = ids
        return self.client.get(f"/api/projects/{self.team.id}/hog_flows/send_calendar/", params)

    def test_calendar_omits_workflow_the_member_cannot_view(self) -> None:
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        member = User.objects.create_and_join(self.organization, "reader@example.com", "testpass")
        visible = self._flow("Visible broadcast", email=_email_step())
        hidden = self._flow("Hidden broadcast", email=_email_step())
        AccessControl.objects.create(
            team=self.team, resource="hog_flow", resource_id=str(hidden.id), access_level="none"
        )
        self.client.force_login(member)

        response = self._get()

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["id"] for row in response.json()] == [str(visible.id)]

    def test_ids_return_only_the_requested_flows(self):
        wanted = self._flow("Launch email", email=_email_step())
        self._flow("Other email", email=_email_step())

        response = self._get(ids=str(wanted.id))
        invalid = self._get(ids="not-an-id")

        assert [row["id"] for row in response.json()] == [str(wanted.id)]
        assert invalid.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("marketing_broadcast", {"email": _email_step("marketing"), "origin_product": "broadcasts"}, True),
            ("uncategorized_email", {"email": _email_step()}, True),
            ("schedule_trigger", {"trigger": {"type": "schedule"}, "email": _email_step()}, True),
            ("transactional_category", {"email": _email_step("transactional")}, False),
            (
                "transactional_email_product",
                {"trigger": {"type": "batch"}, "email": _email_step(), "origin_product": "transactional_emails"},
                False,
            ),
            ("no_email_step", {}, False),
            ("draft", {"email": _email_step(), "flow_status": "draft"}, False),
            ("event_trigger", {"trigger": {"type": "event"}, "email": _email_step()}, False),
        ]
    )
    def test_lists_only_active_scheduled_email_flows_that_are_not_transactional(self, _name, flow_kwargs, listed):
        hog_flow = self._flow("Flow", **flow_kwargs)

        response = self._get()

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["id"] for row in response.json()] == ([str(hog_flow.id)] if listed else [])

    def test_returns_card_fields_and_only_the_runs_inside_the_range(self):
        hog_flow = self._flow("October update", email=_email_step("marketing", to="team@example.com"))
        HogFlowSchedule.objects.create(
            team=self.team,
            hog_flow=hog_flow,
            rrule="FREQ=DAILY;COUNT=1",
            starts_at=self.RANGE_START,
            timezone="UTC",
            status="completed",
        )
        self._run(hog_flow, self.RANGE_START - timedelta(seconds=1))
        inside = self._run(hog_flow, self.RANGE_START)

        [row] = self._get().json()

        assert row["name"] == "October update"
        assert row["trigger_type"] == "batch"
        assert row["audience_properties"] == BATCH_AUDIENCE
        assert row["message_category_id"] == "category-1"
        assert row["user_access_level"] == "editor"
        assert "actions" not in row
        assert [schedule["status"] for schedule in row["schedules"]] == ["active"]
        assert [job["id"] for job in row["batch_jobs"]] == [inside]

    def test_a_flow_with_only_a_past_run_inside_the_range_is_listed(self):
        hog_flow = self._flow("Sent broadcast", email=_email_step("marketing"))
        HogFlowSchedule.objects.filter(hog_flow=hog_flow).update(status="completed")
        self._run(hog_flow, self.RANGE_START + timedelta(days=2))

        assert [row["id"] for row in self._get().json()] == [str(hog_flow.id)]
        assert self._get(end=self.RANGE_START + timedelta(days=1)).json() == []

    @parameterized.expand([("end_before_start", -1), ("range_too_long", 93)])
    def test_rejects_an_unusable_range(self, _name, days):
        response = self._get(end=self.RANGE_START + timedelta(days=days))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "end"
