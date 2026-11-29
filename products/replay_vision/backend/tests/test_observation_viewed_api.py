from django.utils import timezone

from parameterized import parameterized

from posthog.models import Team, User

from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.tests.test_api import _VisionAPITestCase


class TestObservationViewed(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scanner = self._create_scanner()
        self.observation = ReplayObservation.objects.create(
            scanner=self.scanner,
            team=self.team,
            session_id="sess-1",
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
            triggered_by=ObservationTrigger.ON_DEMAND,
            scanner_result={
                "model_output": {"verdict": "no", "confidence": 0.9, "scanner_type": "monitor"},
                "signals_count": 0,
            },
        )

    @parameterized.expand(
        [
            ("scanner route", lambda self: f"{self.observations_url(self.scanner.id)}{self.observation.id}/"),
            (
                "session route",
                lambda self: f"/api/environments/{self.team.id}/vision/observations/{self.observation.id}/",
            ),
        ]
    )
    def test_viewed_is_recorded_per_user(self, _name: str, detail_url) -> None:
        url = detail_url(self)
        assert self.client.get(url).json()["viewed"] is False

        assert self.client.post(f"{url}viewed/").status_code == 204
        assert self.client.get(url).json()["viewed"] is True
        assert self.client.get(self.observations_url(self.scanner.id)).json()["results"][0]["viewed"] is True

        other = User.objects.create_and_join(self.organization, "other@posthog.com", None)
        self.client.force_login(other)
        assert self.client.get(url).json()["viewed"] is False

    @parameterized.expand([("viewed",), ("feed_dismissal",)])
    def test_repeated_per_user_mark_in_child_environment(self, action: str) -> None:
        child = Team.objects.create(organization=self.organization, project=self.team.project, parent_team=self.team)
        scanner = self._create_scanner(team=child)
        observation = ReplayObservation.objects.create(
            scanner=scanner,
            team=child,
            session_id="child-sess",
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
            triggered_by=ObservationTrigger.ON_DEMAND,
        )
        url = f"/api/environments/{child.id}/vision/observations/{observation.id}/{action}/"

        assert [self.client.post(url).status_code for _ in range(2)] == [204, 204]
