from datetime import timedelta
from typing import Any, Optional

import time_machine
from posthog.test.base import APIBaseTest, FuzzyInt, QueryMatchingTest

from rest_framework import status

from posthog.api.my_notifications import NOTIFICATION_HISTORY_WINDOW
from posthog.models import NotificationViewed, OrganizationMembership, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.test.insight_queries import default_pageview_query
from posthog.test.project_access import enable_access_control

from products.access_control.backend.facade.testing import create_access_control
from products.cdp.backend.models.hog_functions.hog_function import HogFunction


def _feature_flag_json_payload(key: str) -> dict:
    return {
        "key": key,
        "name": "",
        "filters": {
            "groups": [{"properties": [], "rollout_percentage": None}],
            "multivariate": None,
        },
        "deleted": False,
        "active": True,
        "created_by": None,
        "ensure_experience_continuity": False,
        "experiment_set": None,
    }


# The feed only looks back a bounded window, so read the fixtures from the day they were written.
@time_machine.travel("2023-08-17", tick=False)
class TestMyNotifications(APIBaseTest, QueryMatchingTest):
    def setUp(self) -> None:
        super().setUp()
        self.other_user = User.objects.create_and_join(
            organization=self.organization,
            email="other_user@posthog.com",
            password="",
        )
        self.third_user = User.objects.create_and_join(
            organization=self.organization,
            email="third_user@posthog.com",
            password="",
        )

        # user one has created 10 insights and 2 flags
        # user two has edited them all
        # user three has edited most of them after that
        self._create_and_edit_things()

        self.client.force_login(self.user)

    def tearDown(self):
        super().tearDown()
        self.client.force_login(self.user)

    def _create_insight(
        self,
        data: dict[str, Any],
        team_id: Optional[int] = None,
        expected_status: int = status.HTTP_201_CREATED,
    ) -> tuple[int, dict[str, Any]]:
        if team_id is None:
            team_id = self.team.id

        if "query" not in data:
            data["query"] = default_pageview_query()

        response = self.client.post(f"/api/projects/{team_id}/insights", data=data)
        self.assertEqual(response.status_code, expected_status)

        response_json = response.json()
        return response_json.get("id", None), response_json

    def _create_and_edit_things(self):
        with time_machine.travel("2023-08-17", tick=False) as frozen_time:
            # add microsecond offset to test if timestamp precision mismatches are handled correctly
            frozen_time.shift(timedelta(microseconds=123))

            # almost every change below will be more than 5 minutes apart
            created_insights = []
            for _ in range(0, 11):
                frozen_time.shift(timedelta(minutes=6))
                insight_id, _ = self._create_insight({})
                created_insights.append(insight_id)

            frozen_time.shift(timedelta(minutes=6))
            flag_one = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                _feature_flag_json_payload("one"),
            ).json()["id"]

            frozen_time.shift(timedelta(minutes=6))
            flag_two = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                _feature_flag_json_payload("two"),
            ).json()["id"]

            frozen_time.shift(timedelta(minutes=6))

            notebook_json = self.client.post(
                f"/api/projects/{self.team.id}/notebooks/",
                {"content": "print('hello world')", "name": "notebook"},
            ).json()

            # other user now edits them
            notebook_version = self._edit_them_all(
                created_insights,
                flag_one,
                flag_two,
                notebook_json["short_id"],
                notebook_json["version"],
                self.other_user,
                frozen_time,
            )
            # third user edits them
            self._edit_them_all(
                created_insights,
                flag_one,
                flag_two,
                notebook_json["short_id"],
                notebook_version,
                self.third_user,
                frozen_time,
            )

    def _edit_them_all(
        self,
        created_insights: list[int],
        flag_one: str,
        flag_two: str,
        notebook_short_id: str,
        notebook_version: int,
        the_user: User,
        frozen_time: time_machine.Traveller,
    ) -> int:
        self.client.force_login(the_user)
        for created_insight_id in created_insights[:7]:
            frozen_time.shift(timedelta(minutes=6))
            update_response = self.client.patch(
                f"/api/projects/{self.team.id}/insights/{created_insight_id}",
                {"name": f"{created_insight_id}-insight-changed-by-{the_user.id}"},
            )
            self.assertEqual(update_response.status_code, status.HTTP_200_OK)

            frozen_time.shift(timedelta(minutes=6))
        assert (
            self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_one}",
                {"name": f"one-edited-by-{the_user.id}"},
            ).status_code
            == status.HTTP_200_OK
        )

        frozen_time.shift(timedelta(minutes=6))
        assert (
            self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_two}",
                {"name": f"two-edited-by-{the_user.id}"},
            ).status_code
            == status.HTTP_200_OK
        )

        frozen_time.shift(timedelta(minutes=6))
        # notebooks save while you're typing so, we get multiple activities per edit
        for typed_text in [
            "print",
            "print(",
            "print('hello world again')",
            "print('hello world again from ",
            f"print('hello world again from {the_user.id}')",
        ]:
            frozen_time.shift(timedelta(seconds=5))
            assert (
                self.client.patch(
                    f"/api/projects/{self.team.id}/notebooks/{notebook_short_id}",
                    {"content": typed_text, "version": notebook_version},
                ).status_code
                == status.HTTP_200_OK
            )
            notebook_version = notebook_version + 1

        return notebook_version

    def test_can_get_top_ten_important_changes(self) -> None:
        # user one is shown the most recent 10 of those changes
        self.client.force_login(self.user)
        changes = self.client.get(f"/api/projects/{self.team.id}/my_notifications")
        assert changes.status_code == status.HTTP_200_OK
        results = changes.json()["results"]
        assert len(results) == 10
        assert [c["scope"] for c in results] == [
            "Notebook",
            "FeatureFlag",
            "FeatureFlag",
            "Insight",
            "Insight",
            "Insight",
            "Insight",
            "Insight",
            "Insight",
            "Insight",
        ]
        assert [c["unread"] for c in results] == [True] * 10

    def test_can_get_top_ten_important_changes_including_my_edits(self) -> None:
        # user two is _also_ shown the most recent 10 of those changes
        # because they edited those things
        # and they were then changed
        self.client.force_login(self.other_user)
        changes = self.client.get(f"/api/projects/{self.team.id}/my_notifications")
        assert changes.status_code == status.HTTP_200_OK
        results = changes.json()["results"]
        assert [(c["user"]["id"], c["scope"]) for c in results] == [
            (
                self.third_user.pk,
                "Notebook",
            ),
            (
                self.third_user.pk,
                "FeatureFlag",
            ),
            (
                self.third_user.pk,
                "FeatureFlag",
            ),
            (
                self.third_user.pk,
                "Insight",
            ),
            (
                self.third_user.pk,
                "Insight",
            ),
            (
                self.third_user.pk,
                "Insight",
            ),
            (
                self.third_user.pk,
                "Insight",
            ),
            (
                self.third_user.pk,
                "Insight",
            ),
            (
                self.third_user.pk,
                "Insight",
            ),
            (
                self.third_user.pk,
                "Insight",
            ),
        ]
        assert [c["unread"] for c in results] == [True] * 10

    def test_hides_changes_to_a_flag_the_reader_is_denied(self) -> None:
        flags = self.client.get(f"/api/projects/{self.team.id}/feature_flags/").json()["results"]
        flag_ids = {flag["key"]: str(flag["id"]) for flag in flags}
        enable_access_control(self.organization)
        create_access_control(
            team_id=self.team.id,
            resource="feature_flag",
            resource_id=flag_ids["one"],
            access_level="none",
            organization_member_id=OrganizationMembership.objects.get(user=self.other_user).id,
        )

        self.client.force_login(self.other_user)
        results = self.client.get(f"/api/projects/{self.team.id}/my_notifications").json()["results"]

        assert {c["item_id"] for c in results if c["scope"] == "FeatureFlag"} == {flag_ids["two"]}

    def test_reading_notifications_marks_them_read(self):
        self.client.force_login(self.user)

        changes = self.client.get(f"/api/projects/{self.team.id}/my_notifications?unread=true")
        assert changes.status_code == status.HTTP_200_OK
        assert len(changes.json()["results"]) == 10
        assert changes.json()["last_read"] is None
        assert [c["unread"] for c in changes.json()["results"]] == [True] * 10
        assert [c["created_at"] for c in changes.json()["results"]] == [
            # time is frozen in test setup so
            "2023-08-17T04:36:50.000123Z",
            "2023-08-17T04:30:25.000123Z",
            "2023-08-17T04:24:25.000123Z",
            "2023-08-17T04:18:25.000123Z",
            "2023-08-17T04:06:25.000123Z",
            "2023-08-17T03:54:25.000123Z",
            "2023-08-17T03:42:25.000123Z",
            "2023-08-17T03:30:25.000123Z",
            "2023-08-17T03:18:25.000123Z",
            "2023-08-17T03:06:25.000123Z",
        ]
        most_recent_date = changes.json()["results"][2]["created_at"]

        # the user can mark where they have read up to
        bookmark_response = self.client.post(
            f"/api/projects/{self.team.id}/my_notifications/bookmark",
            {"bookmark": most_recent_date},
        )
        assert bookmark_response.status_code == status.HTTP_204_NO_CONTENT

        changes = self.client.get(f"/api/projects/{self.team.id}/my_notifications?unread=true")
        assert changes.status_code == status.HTTP_200_OK
        assert changes.json()["last_read"] == "2023-08-17T04:24:25.000123Z"
        assert [c["unread"] for c in changes.json()["results"]] == [True, True]

    def test_masks_destination_values_in_rows_written_before_the_mask(self) -> None:
        destination = HogFunction.objects.create(
            team=self.team, created_by=self.user, name="Example destination", type="destination", hog="return 1"
        )
        with time_machine.travel("2023-08-17T05:00:00Z", tick=False):
            ActivityLog.objects.create(
                team_id=self.team.id,
                organization_id=self.organization.id,
                user=self.other_user,
                scope="HogFunction",
                activity="updated",
                item_id=str(destination.id),
                detail={
                    "name": "Example destination",
                    "changes": [
                        {
                            "type": "HogFunction",
                            "field": "inputs",
                            "action": "changed",
                            "before": {"api_key": {"value": "example-private-before"}},
                            "after": {"api_key": {"value": "example-private-after"}},
                        }
                    ],
                },
            )
            changes = self.client.get(f"/api/projects/{self.team.id}/my_notifications")

        assert changes.status_code == status.HTTP_200_OK
        newest = changes.json()["results"][0]
        assert newest["item_id"] == str(destination.id)
        assert newest["detail"]["changes"][0]["before"] == {"api_key": "masked"}
        assert newest["detail"]["changes"][0]["after"] == {"api_key": "changed"}
        assert "example-private" not in changes.content.decode()

    def test_changes_older_than_the_history_window_are_not_shown(self) -> None:
        with time_machine.travel("2023-08-17", tick=False) as frozen_time:
            frozen_time.shift(NOTIFICATION_HISTORY_WINDOW + timedelta(days=1))
            self.client.force_login(self.user)
            changes = self.client.get(f"/api/projects/{self.team.id}/my_notifications")

        assert changes.status_code == status.HTTP_200_OK
        assert changes.json()["results"] == []

    def test_notifications_viewed_n_plus_1(self) -> None:
        for i in range(1, 9):
            if i % 3 == 0:
                user = self.user
            elif i % 3 == 1:
                user = self.other_user
            else:
                user = self.third_user

            NotificationViewed.objects.update_or_create(
                user=user, defaults={"last_viewed_activity_date": f"2023-0{i}-17T04:36:50Z"}
            )

            with self.assertNumQueries(FuzzyInt(14, 14)):
                self.client.get(f"/api/projects/{self.team.id}/my_notifications")

    def test_microsecond_precision_mismatch(self):
        self.client.force_login(self.user)

        # get all unread
        changes = self.client.get(f"/api/projects/{self.team.id}/my_notifications?unread=true")
        assert changes.status_code == status.HTTP_200_OK
        assert len(changes.json()["results"]) == 10
        assert changes.json()["last_read"] is None
        assert [c["unread"] for c in changes.json()["results"]] == [True] * 10
        assert [c["created_at"] for c in changes.json()["results"]] == [
            # time is frozen in test setup so
            "2023-08-17T04:36:50.000123Z",
            "2023-08-17T04:30:25.000123Z",
            "2023-08-17T04:24:25.000123Z",
            "2023-08-17T04:18:25.000123Z",
            "2023-08-17T04:06:25.000123Z",
            "2023-08-17T03:54:25.000123Z",
            "2023-08-17T03:42:25.000123Z",
            "2023-08-17T03:30:25.000123Z",
            "2023-08-17T03:18:25.000123Z",
            "2023-08-17T03:06:25.000123Z",
        ]

        # mark where we have read up to but zero out the microseconds
        bookmark_response = self.client.post(
            f"/api/projects/{self.team.id}/my_notifications/bookmark",
            {"bookmark": "2023-08-17T04:36:50.000000Z"},
        )
        assert bookmark_response.status_code == status.HTTP_204_NO_CONTENT

        # verify that all of the notifications are now marked as read
        changes = self.client.get(f"/api/projects/{self.team.id}/my_notifications?unread=true")
        assert changes.status_code == status.HTTP_200_OK
        assert changes.json()["last_read"] == "2023-08-17T04:36:50Z"
        assert changes.json()["results"] == []
