import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.models import Team
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User
from posthog.test.project_access import enable_access_control

from products.access_control.backend.models.access_control import AccessControl
from products.web_analytics.backend.models import (
    WebAnalyticsAchievementProgress,
    WebAnalyticsInteraction,
    WebAnalyticsUserConfig,
    WebAnalyticsVisit,
)

_VIEWSET = "products.web_analytics.backend.api.web_analytics_achievements"
_TASKS = "products.web_analytics.backend.achievements.tasks"


class TestAchievementsAPI(APIBaseTest):
    def _url(self, action: str) -> str:
        return f"/api/projects/{self.team.id}/web_analytics_achievements/{action}/"

    @parameterized.expand(
        [
            ("no_body", None, True),
            ("recompute_on", {"recompute_achievements": True}, True),
            ("recompute_off", {"recompute_achievements": False}, False),
        ]
    )
    def test_record_visit_creates_one_row_per_day_and_recomputes_when_asked(
        self, _name: str, body: dict | None, expect_progress: bool
    ) -> None:
        with patch(f"{_TASKS}.streak_arm_for_user", return_value=None):
            first = self.client.post(self._url("record_visit"), body, format="json")
            self.client.post(self._url("record_visit"), body, format="json")

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertTrue(first.json()["recorded"])
        self.assertEqual(WebAnalyticsVisit.objects.for_team(self.team.id).filter(user=self.user).count(), 1)
        self.assertEqual(
            WebAnalyticsAchievementProgress.objects.for_team(self.team.id).filter(user=self.user).exists(),
            expect_progress,
        )

    @pytest.mark.ee
    def test_a_web_analytics_viewer_can_record_a_visit(self) -> None:
        enable_access_control(self.organization)
        viewer = User.objects.create_and_join(self.organization, "viewer@posthog.com", "testtest")
        AccessControl.objects.create(
            team=self.team,
            resource="web_analytics",
            access_level="viewer",
            organization_member=OrganizationMembership.objects.get(user=viewer, organization=self.organization),
        )
        self.client.force_login(viewer)

        response = self.client.post(self._url("record_visit"), {"recompute_achievements": False}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(WebAnalyticsVisit.objects.for_team(self.team.id).filter(user=viewer).exists())

    def test_a_read_scoped_api_key_records_nothing(self) -> None:
        key = self.create_personal_api_key_with_scopes(["web_analytics:read"])
        self.client.logout()

        response = self.client.post(
            self._url("record_visit"), {}, format="json", headers={"authorization": f"Bearer {key}"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["recorded"])
        self.assertFalse(WebAnalyticsVisit.objects.for_team(self.team.id).filter(user=self.user).exists())
        self.assertFalse(WebAnalyticsAchievementProgress.objects.for_team(self.team.id).filter(user=self.user).exists())

    def test_record_interaction_recomputes_progress(self) -> None:
        with patch(f"{_TASKS}.streak_arm_for_user", return_value=None):
            response = self.client.post(self._url("record_interaction"), {"interaction_kind": "data"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        progress = WebAnalyticsAchievementProgress.objects.for_team(self.team.id).get(
            user=self.user, track_key="explorer"
        )
        self.assertEqual(progress.current_stage, 1)
        self.assertEqual(progress.progress_value, 1)
        self.assertEqual(progress.state["pending_celebrations"], [1])

    def test_overview_returns_the_four_user_tracks(self) -> None:
        with patch(f"{_VIEWSET}.streak_arm_for_user", return_value="daily-only"):
            response = self.client.get(self._url("overview"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(
            {track["key"] for track in body["definitions"]}, {"streak", "loyalty", "explorer", "detective"}
        )

    def test_overview_ignores_retired_team_track_rows(self) -> None:
        WebAnalyticsAchievementProgress(
            team=self.team,
            user=None,
            track_key="conversions",
            current_stage=1,
            progress_value=1,
            state={"pending_celebrations": [1], "unlocked_stages": {"1": "2026-06-15T00:00:00+00:00"}},
        ).save()
        with patch(f"{_VIEWSET}.streak_arm_for_user", return_value="daily-only"):
            response = self.client.get(self._url("overview"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["user_progress"], [])
        self.assertEqual(response.json()["pending_celebrations"], [])

    def test_acknowledge_celebration_is_idempotent(self) -> None:
        WebAnalyticsAchievementProgress(
            team=self.team,
            user=self.user,
            track_key="loyalty",
            current_stage=2,
            progress_value=15,
            state={"pending_celebrations": [2], "unlocked_stages": {}},
        ).save()

        first = self.client.post(self._url("acknowledge_celebration"), {"track_key": "loyalty", "stage": 2})
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertTrue(first.json()["acknowledged"])
        progress = WebAnalyticsAchievementProgress.objects.for_team(self.team.id).get(
            user=self.user, track_key="loyalty"
        )
        self.assertEqual(progress.state["pending_celebrations"], [])

        second = self.client.post(self._url("acknowledge_celebration"), {"track_key": "loyalty", "stage": 2})
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertFalse(second.json()["acknowledged"])

    def test_overview_is_team_scoped(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        WebAnalyticsAchievementProgress(
            team=other_team, user=self.user, track_key="loyalty", current_stage=3, progress_value=30, state={}
        ).save()
        with patch(f"{_VIEWSET}.streak_arm_for_user", return_value=None):
            response = self.client.get(self._url("overview"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["user_progress"], [])

    def test_acknowledge_celebration_is_team_scoped(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        WebAnalyticsAchievementProgress(
            team=other_team,
            user=self.user,
            track_key="loyalty",
            current_stage=2,
            progress_value=15,
            state={"pending_celebrations": [2], "unlocked_stages": {}},
        ).save()

        response = self.client.post(self._url("acknowledge_celebration"), {"track_key": "loyalty", "stage": 2})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["acknowledged"])

        other_row = WebAnalyticsAchievementProgress.objects.for_team(other_team.id).get(
            user=self.user, track_key="loyalty"
        )
        self.assertEqual(other_row.state["pending_celebrations"], [2])

    def test_overview_exposes_stage_unlock_timestamps(self) -> None:
        WebAnalyticsAchievementProgress(
            team=self.team,
            user=self.user,
            track_key="loyalty",
            current_stage=2,
            progress_value=15,
            state={
                "unlocked_stages": {
                    "1": "2026-06-10T00:00:00+00:00",
                    "2": "2026-06-15T00:00:00+00:00",
                }
            },
        ).save()

        with patch(f"{_VIEWSET}.streak_arm_for_user", return_value=None):
            response = self.client.get(self._url("overview"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        loyalty = next(row for row in response.json()["user_progress"] if row["track_key"] == "loyalty")
        self.assertEqual(set(loyalty["unlocked_at"].keys()), {"1", "2"})
        self.assertTrue(loyalty["unlocked_at"]["2"].startswith("2026-06-15"))

    @patch(f"{_VIEWSET}.recompute_web_analytics_achievements")
    def test_record_interaction_increments_counter(self, mock_recompute) -> None:
        first = self.client.post(self._url("record_interaction"), {"interaction_kind": "data"})
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertTrue(first.json()["recorded"])
        self.client.post(self._url("record_interaction"), {"interaction_kind": "data"})

        interaction = WebAnalyticsInteraction.objects.for_team(self.team.id).get(user=self.user, kind="data")
        self.assertEqual(interaction.count, 2)

    def test_record_interaction_rejects_unknown_kind(self) -> None:
        response = self.client.post(self._url("record_interaction"), {"interaction_kind": "bogus"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_preferences_default_is_not_opted_out(self) -> None:
        response = self.client.get(self._url("preferences"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["achievements_opt_out"])

    def test_preferences_round_trip(self) -> None:
        opt_out = self.client.post(self._url("preferences"), {"achievements_opt_out": True})
        self.assertEqual(opt_out.status_code, status.HTTP_200_OK)
        self.assertTrue(opt_out.json()["achievements_opt_out"])
        self.assertTrue(self.client.get(self._url("preferences")).json()["achievements_opt_out"])

        opt_in = self.client.post(self._url("preferences"), {"achievements_opt_out": False})
        self.assertFalse(opt_in.json()["achievements_opt_out"])
        self.assertFalse(self.client.get(self._url("preferences")).json()["achievements_opt_out"])

    def test_preferences_are_scoped_per_project(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        self.client.post(self._url("preferences"), {"achievements_opt_out": True})

        other_url = f"/api/projects/{other_team.id}/web_analytics_achievements/preferences/"
        self.assertFalse(self.client.get(other_url).json()["achievements_opt_out"])
        self.assertEqual(
            WebAnalyticsUserConfig.objects.for_team(self.team.id).filter(user=self.user).count(),
            1,
        )
