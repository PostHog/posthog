from datetime import timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from products.today.backend.facade.enums import WrappedStatus
from products.today.backend.logic.wrapped import lifecycle
from products.today.backend.logic.wrapped.script import build_script, script_lines
from products.today.backend.models import TodayWrapped
from products.today.backend.temporal.inputs import WRAPPED_WORKFLOW_NAME, ComputeWrappedInputs
from products.today.backend.tests.conftest import TodayTeamScopedTestMixin
from products.today.backend.tests.test_wrapped_script import full_stats


def _temporal() -> MagicMock:
    connect = MagicMock()
    connect.return_value.start_workflow = AsyncMock()
    return connect


class TestTodayWrappedAPI(TodayTeamScopedTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.url = f"/api/projects/{self.team.id}/today/wrapped/"

    def _flag(self, enabled: bool = True):
        return patch("products.today.backend.feature_flags.feature_enabled_or_false", return_value=enabled)

    def _row(self, status: WrappedStatus, age: timedelta = timedelta(0), voiced: bool = False) -> TodayWrapped:
        script = build_script(full_stats())
        if voiced:
            script_lines(script)["intro"]["audio"] = "intro"
        return TodayWrapped.objects.for_team(self.team.id).create(
            team_id=self.team.id, year=2026, status=status, script=script, created_at=timezone.now() - age
        )

    @parameterized.expand(
        [("get", "get", ""), ("generate", "post", "generate/"), ("audio", "get", "audio/?line=intro")]
    )
    def test_wrapped_is_hidden_without_the_flag(self, _name: str, method: str, path: str) -> None:
        self._row(WrappedStatus.READY, voiced=True)
        connect = _temporal()

        with self._flag(False), patch.object(lifecycle, "sync_connect", connect):
            response = getattr(self.client, method)(f"{self.url}{path}")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        connect.return_value.start_workflow.assert_not_called()

    def test_generate_starts_one_run_and_the_script_shows_once_it_is_ready(self) -> None:
        connect = _temporal()
        with self._flag(), patch.object(lifecycle, "sync_connect", connect):
            before = self.client.get(self.url).json()
            first = self.client.post(f"{self.url}generate/").json()
            cache.clear()
            second = self.client.post(f"{self.url}generate/").json()
            row = TodayWrapped.objects.for_team(self.team.id).get()
            name, inputs = connect.return_value.start_workflow.call_args.args
            row.script = build_script(full_stats())
            row.save()
            lifecycle.finalize(self.team.id, str(row.id))
            ready = self.client.get(self.url).json()
            third = self.client.post(f"{self.url}generate/").json()

        assert (before, first, second) == (
            {"status": "not_started", "year": 2026, "script": None},
            {"status": "computing", "year": 2026, "script": None},
            {"status": "computing", "year": 2026, "script": None},
        )
        assert connect.return_value.start_workflow.call_count == 1
        assert (name, inputs) == (
            WRAPPED_WORKFLOW_NAME,
            ComputeWrappedInputs(team_id=self.team.id, wrapped_id=str(row.id)),
        )
        assert row.requested_by_user_id == self.user.id
        assert ready["status"] == third["status"] == "ready"
        assert [scene["type"] for scene in ready["script"]["scenes"]][:2] == ["ridge", "river"]
        assert "audio" not in ready["script"]["intro"]

    @parameterized.expand(
        [
            ("failed", WrappedStatus.FAILED, timedelta(0), "failed", True),
            ("computing with no live run", WrappedStatus.COMPUTING, timedelta(minutes=16), "failed", True),
            ("computing", WrappedStatus.COMPUTING, timedelta(minutes=14), "computing", False),
        ]
    )
    def test_only_a_failed_or_stale_wrapped_starts_again(
        self, _name: str, stored: WrappedStatus, age: timedelta, shown: str, restarts: bool
    ) -> None:
        row = self._row(stored, age)
        connect = _temporal()

        with self._flag(), patch.object(lifecycle, "sync_connect", connect):
            before = self.client.get(self.url).json()
            after = self.client.post(f"{self.url}generate/").json()

        assert (before["status"], after["status"]) == (shown, "computing")
        assert connect.return_value.start_workflow.called is restarts
        assert TodayWrapped.objects.for_team(self.team.id).get().id == row.id

    def test_a_run_that_cannot_start_leaves_the_wrapped_failed(self) -> None:
        connect = _temporal()
        connect.return_value.start_workflow.side_effect = RuntimeError("Temporal is down.")

        with self._flag(), patch.object(lifecycle, "sync_connect", connect):
            response = self.client.post(f"{self.url}generate/")

        assert response.json()["status"] == "failed"

    @parameterized.expand(
        [
            ("a recorded line", "intro", status.HTTP_200_OK),
            ("a line without a recording", "outro", status.HTTP_404_NOT_FOUND),
            ("not a line", "s9-n0", status.HTTP_404_NOT_FOUND),
            ("a path", "../../other/intro", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_audio_is_served_only_for_lines_the_script_recorded(self, _name: str, line: str, expected: int) -> None:
        row = self._row(WrappedStatus.READY, voiced=True)

        with self._flag(), patch.object(lifecycle.object_storage, "read_bytes", return_value=b"mp3") as read:
            response = self.client.get(f"{self.url}audio/", {"line": line})

        assert response.status_code == expected
        if expected == status.HTTP_200_OK:
            assert (response.content, response["Content-Type"]) == (b"mp3", "audio/mpeg")
            read.assert_called_once_with(f"today_wrapped/{self.team.id}/{row.id}/intro.mp3", missing_ok=True)
        else:
            read.assert_not_called()
