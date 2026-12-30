from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import transaction

from rest_framework import status

from products.signals.backend.facade.api import record_slack_report_discussion
from products.signals.backend.models import SignalReport, SignalReportAction
from products.signals.backend.report_action_events import REPORT_ACTION_RECORDED_EVENT

CAPTURE = "products.signals.backend.report_action_events.posthoganalytics.capture"


class TestSignalReportActionEvents(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.report = SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.READY, title="Checkout errors spiked"
        )

    def _viewed_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/viewed/"

    def _feedback_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/feedback/"

    def _read_state_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/read_state/"

    def _assert_action_event(self, call_kwargs: dict, *, report_id: str, action_type: str, surface: str | None) -> None:
        assert call_kwargs["event"] == REPORT_ACTION_RECORDED_EVENT
        assert call_kwargs["distinct_id"] == self.user.distinct_id
        props = call_kwargs["properties"]
        assert props["report_id"] == report_id
        assert props["team_id"] == self.team.id
        assert props["action_type"] == action_type
        assert props["user_uuid"] == str(self.user.uuid)
        assert props["user_distinct_id"] == self.user.distinct_id
        assert props.get("surface") == surface

    @patch(CAPTURE)
    def test_two_views_capture_two_events_and_keep_one_upserted_row(self, capture) -> None:
        for _ in range(2):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self._viewed_url(str(self.report.id)))
            assert response.status_code == status.HTTP_204_NO_CONTENT

        actions = SignalReportAction.objects.for_team(self.team.id).filter(report=self.report, user=self.user)
        assert actions.count() == 1
        assert actions.get().count == 2
        assert capture.call_count == 2
        for call in capture.call_args_list:
            self._assert_action_event(call.kwargs, report_id=str(self.report.id), action_type="view", surface="inbox")

    @patch(CAPTURE)
    def test_feedback_captures_the_acting_user_on_the_event(self, capture) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._feedback_url(str(self.report.id)), {"sentiment": "positive"}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        capture.assert_called_once()
        self._assert_action_event(
            capture.call_args.kwargs, report_id=str(self.report.id), action_type="feedback", surface="inbox"
        )

    @patch(CAPTURE)
    def test_bulk_read_state_captures_one_event_per_report_and_none_for_read_only_requests(self, capture) -> None:
        second_report = SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.READY, title="Slow dashboard"
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._read_state_url(),
                {"report_ids": [str(self.report.id), str(second_report.id)], "read": True},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert capture.call_count == 2
        assert {call.kwargs["properties"]["report_id"] for call in capture.call_args_list} == {
            str(self.report.id),
            str(second_report.id),
        }
        for call in capture.call_args_list:
            assert call.kwargs["properties"]["action_type"] == "read"
            assert call.kwargs["properties"]["surface"] == "inbox"
            assert call.kwargs["properties"]["user_uuid"] == str(self.user.uuid)

        capture.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            read_only = self.client.post(self._read_state_url(), {"report_ids": [str(self.report.id)]}, format="json")
        assert read_only.status_code == status.HTTP_200_OK
        assert capture.call_count == 0

    @patch(CAPTURE)
    def test_slack_discussion_event_records_the_slack_surface(self, capture) -> None:
        with patch("products.signals.backend.task_run_artefacts.record_report_task") as record_task:
            with self.captureOnCommitCallbacks(execute=True):
                record_slack_report_discussion(
                    team_id=self.team.id,
                    report_id=str(self.report.id),
                    task_id="task-123",
                    user_id=self.user.id,
                    question="Why did this fire?",
                )

        record_task.assert_called_once()
        capture.assert_called_once()
        self._assert_action_event(
            capture.call_args.kwargs, report_id=str(self.report.id), action_type="slack_discussion", surface="slack"
        )

    @patch(CAPTURE, side_effect=RuntimeError("capture is down"))
    def test_capture_failure_never_fails_the_request_or_drops_the_action_row(self, _capture) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._viewed_url(str(self.report.id)))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert SignalReportAction.objects.for_team(self.team.id).filter(report=self.report, user=self.user).exists()

    @patch(CAPTURE)
    def test_no_event_is_captured_when_the_action_write_rolls_back(self, capture) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    SignalReportAction.record(
                        team_id=self.team.id,
                        report_id=str(self.report.id),
                        user_id=self.user.id,
                        action_type=SignalReportAction.ActionType.VIEW,
                        surface="inbox",
                    )
                    raise RuntimeError("boom")

        assert capture.call_count == 0
        assert not SignalReportAction.objects.for_team(self.team.id).filter(report=self.report, user=self.user).exists()
