import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models import User
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.facade.testing import create_access_control
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.observation_window import FlagObservationWindow, FlagWindowState

EDITED_AT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
VERDICT = {
    "verdict": "report",
    "reason": "Only the people with the new value hit the new checkout error.",
    "reversibility": "reversible",
    "reversibility_reason": "The flag only picks which checkout page renders.",
    "analyzed_commit": "0123456789abcdef0123456789abcdef01234567",
}


def _config(rollout: int) -> dict[str, Any]:
    return {
        "active": True,
        "filters": {"groups": [{"properties": [], "rollout_percentage": rollout}]},
        "key": "new-checkout",
        "bucketing_identifier": None,
        "ensure_experience_continuity": False,
        "deleted": False,
    }


class TestFlagWindowJudgment(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.flags = [
            FeatureFlag.objects.create(team=self.team, key=f"flag-{index}", created_by=self.user) for index in range(3)
        ]

    def _window(self, flag: FeatureFlag, state: FlagWindowState, hours: int = 0) -> FlagObservationWindow:
        return FlagObservationWindow.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            feature_flag=flag,
            activity_log_id=uuid.uuid4(),
            edited_at=EDITED_AT + timedelta(hours=hours),
            config_before=_config(10),
            config_after=_config(25),
            state=state,
            suspicious_at=EDITED_AT + timedelta(hours=hours + 2) if state == FlagWindowState.SUSPICIOUS else None,
        )

    def _as_scout(self, scopes: list[str]) -> None:
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(scopes)}")

    def _url(self, suffix: str = "") -> str:
        return f"/api/projects/{self.team.pk}/flag_windows/{suffix}"

    def test_lists_the_oldest_suspicious_windows(self) -> None:
        newer = self._window(self.flags[0], FlagWindowState.SUSPICIOUS, hours=3)
        older = self._window(self.flags[1], FlagWindowState.SUSPICIOUS)
        self._window(self.flags[2], FlagWindowState.OPEN, hours=-1)

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [window["id"] for window in response.json()["results"]] == [str(older.id), str(newer.id)]

    def test_lists_no_flag_payloads(self) -> None:
        window = self._window(self.flags[0], FlagWindowState.SUSPICIOUS)
        config = _config(25)
        config["filters"]["payloads"] = {"true": "an-encrypted-payload"}
        FlagObservationWindow.objects.for_team(self.team.pk).filter(id=window.id).update(
            config_before=config, config_after=config
        )

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK, response.content
        (listed,) = response.json()["results"]
        assert ("payloads" in listed["config_before"]["filters"], "payloads" in listed["config_after"]["filters"]) == (
            False,
            False,
        )

    def test_lists_whether_the_flag_was_deleted(self) -> None:
        window = self._window(self.flags[0], FlagWindowState.SUSPICIOUS)
        FlagObservationWindow.objects.for_team(self.team.pk).filter(id=window.id).update(
            config_before={**_config(25), "deleted": True}
        )

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK, response.content
        (listed,) = response.json()["results"]
        assert (listed["config_before"]["deleted"], listed["config_after"]["deleted"]) == (True, False)

    @parameterized.expand(
        [
            # An object rule denies one flag, so the list leaves it out.
            ("denied_one_flag", [("hidden", "none")]),
            # The member reads no flag except the one an object rule grants, so the list keeps only that one.
            ("granted_one_flag", [(None, "none"), ("shown", "viewer")]),
        ]
    )
    def test_lists_only_the_windows_of_flags_the_member_may_read(
        self, _name: str, rules: list[tuple[str | None, str]]
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        owner = User.objects.create_and_join(self.organization, "flag-owner@example.com", "password123")
        flags = {
            key: FeatureFlag.objects.create(team=self.team, key=key, created_by=owner) for key in ("hidden", "shown")
        }
        for key, access_level in rules:
            create_access_control(
                team_id=self.team.pk,
                resource="feature_flag",
                resource_id=str(flags[key].id) if key else None,
                access_level=access_level,
                organization_member_id=self.organization_membership.id,
            )
        self._window(flags["hidden"], FlagWindowState.SUSPICIOUS)
        shown = self._window(flags["shown"], FlagWindowState.SUSPICIOUS, hours=3)

        with patch("products.feature_flags.backend.flag_windows.judgment.MAX_WINDOWS_PER_RUN", 1):
            response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [window["id"] for window in response.json()["results"]] == [str(shown.id)]

    @parameterized.expand(
        [
            ("scout", ["feature_flag:read", "signal_scout_internal:write"], status.HTTP_200_OK),
            ("api_key_with_flag_write", ["feature_flag:write"], status.HTTP_403_FORBIDDEN),
            ("session", None, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_only_the_scout_records_a_verdict(self, _name: str, scopes: list[str] | None, expected: int) -> None:
        window = self._window(self.flags[0], FlagWindowState.SUSPICIOUS)
        if scopes is not None:
            self._as_scout(scopes)

        response = self.client.post(self._url(f"{window.id}/record_verdict/"), VERDICT, format="json")

        assert response.status_code == expected, response.content
        window.refresh_from_db()
        stored = (
            window.state,
            window.verdict,
            window.verdict_reason,
            window.reversibility,
            window.reversibility_reason,
            window.analyzed_commit,
        )
        if expected == status.HTTP_200_OK:
            assert stored == (
                FlagWindowState.CLOSED,
                "report",
                VERDICT["reason"],
                "reversible",
                VERDICT["reversibility_reason"],
                VERDICT["analyzed_commit"],
            )
        else:
            assert stored == (FlagWindowState.SUSPICIOUS, None, None, None, None, None)

    def test_a_window_takes_one_verdict(self) -> None:
        window = self._window(self.flags[0], FlagWindowState.SUSPICIOUS)
        self._as_scout(["feature_flag:read", "signal_scout_internal:write"])
        url = self._url(f"{window.id}/record_verdict/")

        first = self.client.post(url, VERDICT, format="json")
        second = self.client.post(url, {**VERDICT, "verdict": "dismiss"}, format="json")

        window.refresh_from_db()
        assert (first.status_code, second.status_code, window.verdict, window.close_reason) == (
            status.HTTP_200_OK,
            status.HTTP_409_CONFLICT,
            "report",
            "judged",
        )
