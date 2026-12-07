from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    FuzzyInt,
    QueryMatchingTest,
    snapshot_postgres_queries_context,
)
from unittest.mock import ANY, patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.api.shared import UserBasicSerializer
from posthog.constants import AvailableFeature
from posthog.models import Tag, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.event import MAX_SELECTOR_LENGTH
from posthog.models.organization import OrganizationMembership
from posthog.test.warehouse_access import WAREHOUSE_ACCESS_CONTROL_FLAG, deny_warehouse_table_to_member

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.facade.testing import create_access_control, create_property_access_control
from products.actions.backend.models.action import Action
from products.actions.backend.presentation.views.action import ActionSerializer, ActionStepJSONSerializer
from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.cohorts.backend.models.cohort import Cohort
from products.event_definitions.backend.models import PropertyDefinition
from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.product_analytics.backend.facade.models import Insight

from ee.api.test.base import APILicensedTest


class TestActionApi(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True)
    def test_create_rejects_a_step_filter_through_a_denied_warehouse_table(self, _flag):
        denied_filter = deny_warehouse_table_to_member(self.organization, self.team, self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            data={"name": "internal signup", "steps": [{"event": "$pageview", "properties": [denied_filter]}]},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "steps"
        assert "denied_warehouse_table" in response.json()["detail"]
        assert not Action.objects.filter(team=self.team, name="internal signup").exists()

    @patch("products.actions.backend.presentation.views.action.report_user_action")
    def test_create_action(self, patch_capture, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            data={
                "name": "user signed up",
                "steps": [
                    {
                        "text": "sign up",
                        "selector": "div > button",
                        "url": "/signup",
                    }
                ],
                "description": "Test description",
            },
            headers={"origin": "http://testserver"},
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json() == {
            "id": ANY,
            "name": "user signed up",
            "description": "Test description",
            "post_to_slack": False,
            "slack_message_format": "",
            "steps": [
                {
                    "event": None,
                    "properties": None,
                    "selector": "div > button",
                    "selector_regex": ANY,
                    "selector_warning": None,
                    "tag_name": None,
                    "text": "sign up",
                    "text_matching": None,
                    "href": None,
                    "href_matching": None,
                    "url": "/signup",
                    "url_matching": "contains",
                }
            ],
            "created_at": ANY,
            "created_by": ANY,
            "pinned_at": None,
            "deleted": False,
            "creation_context": None,
            "is_calculating": False,
            "last_calculated_at": ANY,
            "team_id": self.team.id,
            "is_action": True,
            "bytecode_error": None,
            "tags": [],
            "user_access_level": "manager",
        }

        # Assert analytics are sent
        patch_capture.assert_called_once_with(
            ANY,
            "action created",
            {
                "post_to_slack": False,
                "name_length": 14,
                "custom_slack_message_format": False,
                "event_count_precalc": 0,
                "step_count": 1,
                "match_text_count": 1,
                "match_href_count": 0,
                "match_selector_count": 1,
                "match_url_count": 1,
                "has_properties": False,
                "deleted": False,
                "pinned": False,
                "pinned_at": None,
                "creation_context": None,
            },
            team=ANY,
            request=ANY,
        )

    def test_create_action_generates_bytecode(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            data={
                "name": "user signed up",
                "steps": [
                    {
                        "text": "sign up",
                        "selector": "div > button",
                        "url": "/signup",
                    }
                ],
                "description": "Test description",
            },
            headers={"origin": "http://testserver"},
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        action = Action.objects.get(pk=response.json()["id"])
        assert action.bytecode == ["_H", 1, 32, "%/signup%", 32, "$current_url", 32, "properties", 1, 2, 17]

    def test_cant_create_action_with_the_same_name(self, *args):
        original_action = Action.objects.create(name="user signed up", team=self.team)
        user2 = self._create_user("tim2")
        self.client.force_login(user2)

        count = Action.objects.count()

        # Make sure the endpoint works with and without the trailing slash
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            {"name": "user signed up"},
            headers={"origin": "http://testserver"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "unique",
                "detail": f"This project already has an action with this name, ID {original_action.id}",
                "attr": "name",
            },
        )

        self.assertEqual(Action.objects.count(), count)

    def test_cant_create_action_with_empty_name(self, *args):
        count = Action.objects.count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            {"name": ""},
            headers={"origin": "http://testserver"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "blank",
                "detail": "This field may not be blank.",
                "attr": "name",
            },
        )
        self.assertEqual(Action.objects.count(), count)

    def test_cant_create_action_with_invalid_step_regex(self, *args):
        count = Action.objects.count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            {
                "name": "pricing pages",
                "steps": [{"event": "$pageview", "url": "/pricing/\\d+\\", "url_matching": "regex"}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Invalid regular expression: '/pricing/\\d+\\'",
                "attr": "steps",
            },
        )
        self.assertEqual(Action.objects.count(), count)

    def test_cant_create_action_with_overlong_selector(self, *args):
        count = Action.objects.count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            {
                "name": "long selector",
                "steps": [{"event": "$autocapture", "selector": "a" * (MAX_SELECTOR_LENGTH + 1)}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "max_length")
        self.assertEqual(response.json()["attr"], "steps")
        self.assertIn(f"The maximum is {MAX_SELECTOR_LENGTH}", response.json()["detail"])
        self.assertEqual(Action.objects.count(), count)

    def test_cant_create_action_with_whitespace_only_name(self, *args):
        count = Action.objects.count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            {"name": "   "},
            headers={"origin": "http://testserver"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "blank",
                "detail": "This field may not be blank.",
                "attr": "name",
            },
        )
        self.assertEqual(Action.objects.count(), count)

    @time_machine.travel("2021-12-12", tick=False)
    @patch("products.actions.backend.presentation.views.action.report_user_action")
    def test_update_action(self, patch_capture, *args):
        user = self._create_user("test_user_update")
        self.client.force_login(user)

        action = Action.objects.create(
            name="user signed up", team=self.team, steps_json=[{"event": "$autocapture", "text": "sign me up!"}]
        )
        action.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/actions/{action.pk}/",
            data={
                "name": "user signed up 2",
                "steps": [
                    {
                        "event": "$autocapture",
                        "text": "sign up NOW",
                        "selector": "div > button",
                        "properties": [{"key": "$browser", "value": "Chrome"}],
                        "url": None,
                    },
                    {"event": "$pageview", "href": "/a-new-link"},
                ],
                "description": "updated description",
                "created_by": {
                    "id": 1,
                    "distinct_id": "BLKJzxHq4z2d8P1icfpg5wo4eIHaSrMtnotkwdtD8Ok",
                    "first_name": "person",
                    "email": "person@email.com",
                },
                "pinned_at": "2021-12-11T00:00:00Z",
            },
            headers={"origin": "http://testserver"},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["name"] == "user signed up 2"
        assert response.json()["description"] == "updated description"
        assert not response.json()["created_by"]
        assert response.json()["steps"] == [
            {
                "event": "$autocapture",
                "properties": [{"key": "$browser", "value": "Chrome"}],
                "selector": "div > button",
                "selector_regex": ANY,
                "selector_warning": None,
                "tag_name": None,
                "text": "sign up NOW",
                "text_matching": None,
                "href": None,
                "href_matching": None,
                "url": None,
                "url_matching": "contains",
            },
            {
                "event": "$pageview",
                "properties": None,
                "selector": None,
                "selector_regex": None,
                "selector_warning": None,
                "tag_name": None,
                "text": None,
                "text_matching": None,
                "href": "/a-new-link",
                "href_matching": None,
                "url": None,
                "url_matching": "contains",
            },
        ]

        action.refresh_from_db()
        assert action.name == "user signed up 2"

        update_log = ActivityLog.objects.get(scope="Action", item_id=str(action.pk), activity="updated")
        assert update_log.user == user

        # Assert analytics are sent
        patch_capture.assert_called_with(
            user,
            "action updated",
            {
                "post_to_slack": False,
                "name_length": 16,
                "custom_slack_message_format": False,
                "event_count_precalc": 0,
                "step_count": 2,
                "match_text_count": 1,
                "match_href_count": 1,
                "match_selector_count": 1,
                "match_url_count": 0,
                "has_properties": True,
                "updated_by_creator": False,
                "deleted": False,
                "pinned": True,
                "pinned_at": datetime(2021, 12, 12, tzinfo=UTC),
            },
            team=ANY,
            request=ANY,
        )

        # test queries
        with self.assertNumQueries(FuzzyInt(6, 8)):
            # Django session,  user,  team,  org membership, instance setting,  org,
            # count, action
            self.client.get(f"/api/projects/{self.team.id}/actions/")

    def test_update_action_remove_all_steps(self, *args):
        action = Action.objects.create(name="user signed up", team=self.team, steps_json=[{"text": "sign me up!"}])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/actions/{action.pk}/",
            data={"name": "user signed up 2", "steps": []},
            headers={"origin": "http://testserver"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["steps"]), 0)

    def _set_flag_evaluations_mode(self, mode: FlagEvaluationsMode) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization, defaults={"flag_evaluations_mode": mode}
        )

    @parameterized.expand(
        [
            ("events_mode", FlagEvaluationsMode.EVENTS, status.HTTP_201_CREATED),
            ("read_flag_evaluations_mode", FlagEvaluationsMode.READ_FLAG_EVALUATIONS, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_create_action_with_step_on_hidden_event(self, _name, mode, expected_status):
        self._set_flag_evaluations_mode(mode)

        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            data={"name": "flag checks", "steps": [{"event": "$pageview"}, {"event": "$feature_flag_called"}]},
        )

        assert response.status_code == expected_status, response.json()
        created = Action.objects.filter(team=self.team, name="flag checks").exists()
        assert created == (expected_status == status.HTTP_201_CREATED)
        if not created:
            assert (response.json()["code"], response.json()["attr"]) == ("hidden_event", "steps")

    @parameterized.expand(
        [
            (
                "adds_first",
                [{"event": "$pageview"}],
                [{"event": "$pageview"}, {"event": "$feature_flag_called"}],
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "adds_second",
                [{"event": "$feature_flag_called"}],
                [{"event": "$feature_flag_called"}, {"event": "$feature_flag_called"}],
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "edits_existing",
                [{"event": "$feature_flag_called"}],
                [
                    {
                        "event": "$feature_flag_called",
                        "properties": [{"key": "$feature_flag", "value": "beta", "type": "event"}],
                    }
                ],
                status.HTTP_200_OK,
            ),
        ]
    )
    def test_update_action_steps_on_hidden_event(self, _name, stored_steps, steps, expected_status):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.READ_FLAG_EVALUATIONS)
        action = Action.objects.create(name="flag checks", team=self.team, steps_json=stored_steps)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/actions/{action.pk}/",
            data={"name": "flag checks renamed", "steps": steps},
        )

        assert response.status_code == expected_status, response.json()
        action.refresh_from_db()
        if expected_status == status.HTTP_200_OK:
            assert action.name == "flag checks renamed"
            assert [step.properties for step in action.steps] == [step.get("properties") for step in steps]
        else:
            assert response.json()["code"] == "hidden_event"
            assert action.name == "flag checks"

    # This case happens when someone is running behind a proxy, but hasn't set `IS_BEHIND_PROXY`
    def test_http_to_https(self, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            data={"name": "user signed up again"},
            headers={"origin": "https://testserver/"},
        )
        self.assertEqual(response.status_code, 201, response.json())

    @patch("posthoganalytics.capture")
    def test_create_action_event_with_space(self, patch_capture, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            data={"name": "test event", "steps": [{"event": "test_event "}]},
            headers={"origin": "http://testserver"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        action = Action.objects.get(pk=response.json()["id"])
        assert action.steps[0].event == "test_event "

    @time_machine.travel("2021-12-12", tick=False)
    def test_listing_actions_is_not_nplus1(self) -> None:
        # Pre-query to cache things like instance settings
        self.client.get(f"/api/projects/{self.team.id}/actions/")

        # No actions yet, so no tags prefetch query
        with self.assertNumQueries(5), snapshot_postgres_queries_context(self):
            self.client.get(f"/api/projects/{self.team.id}/actions/")

        Action.objects.create(
            team=self.team,
            name="first",
            created_by=User.objects.create_and_join(self.organization, "a", ""),
        )

        # With actions, there's an extra tags prefetch query
        with self.assertNumQueries(6), snapshot_postgres_queries_context(self):
            self.client.get(f"/api/projects/{self.team.id}/actions/")

        Action.objects.create(
            team=self.team,
            name="second",
            created_by=User.objects.create_and_join(self.organization, "b", ""),
        )

        with self.assertNumQueries(6), snapshot_postgres_queries_context(self):
            self.client.get(f"/api/projects/{self.team.id}/actions/")

    @parameterized.expand(
        [
            # No params returns every action (the unchanged default the actions page relies on).
            ("no_params", "", ["alpha", "beta", "gamma", "delta"]),
            ("limit", "?limit=2", ["alpha", "beta"]),
            # offset pages past earlier results without overlapping the first page.
            ("limit_and_offset", "?limit=2&offset=2", ["gamma", "delta"]),
            # search filters by case-insensitive name substring.
            ("search", "?search=ALph", ["alpha"]),
        ]
    )
    def test_listing_actions_supports_limit_offset_and_search(
        self, _name: str, params: str, expected_names: list[str]
    ) -> None:
        # Results are ordered by -last_calculated_at, so pin it (descending with creation
        # order) to make the display order match the alphabetical names deterministically.
        base = datetime(2021, 1, 1, tzinfo=UTC)
        for index, name in enumerate(["alpha", "beta", "gamma", "delta"]):
            Action.objects.create(team=self.team, name=name, last_calculated_at=base - timedelta(minutes=index))

        response = self.client.get(f"/api/projects/{self.team.id}/actions/{params}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([action["name"] for action in response.json()["results"]], expected_names)

    @parameterized.expand(
        [
            ("non_numeric_limit", "limit", "abc"),
            ("negative_limit", "limit", "-1"),
            ("non_numeric_offset", "offset", "abc"),
        ]
    )
    def test_listing_actions_rejects_bad_paging_params(self, _name: str, param: str, value: str) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/actions/?{param}={value}")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], param)

    def test_list_count_reflects_full_filtered_set_not_the_page(self) -> None:
        for name in ["alpha", "beta", "gamma", "delta"]:
            Action.objects.create(team=self.team, name=name)

        response = self.client.get(f"/api/projects/{self.team.id}/actions/?limit=2")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 4)
        self.assertEqual(len(response.json()["results"]), 2)

    def test_listing_actions_filters_by_created_by(self) -> None:
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "")
        Action.objects.create(team=self.team, name="mine", created_by=self.user)
        Action.objects.create(team=self.team, name="theirs", created_by=other)

        mine = self.client.get(f"/api/projects/{self.team.id}/actions/?created_by={self.user.id}")
        self.assertEqual({a["name"] for a in mine.json()["results"]}, {"mine"})
        self.assertEqual(mine.json()["count"], 1)

        both = self.client.get(f"/api/projects/{self.team.id}/actions/?created_by={self.user.id},{other.id}")
        self.assertEqual({a["name"] for a in both.json()["results"]}, {"mine", "theirs"})

    def test_listing_actions_filters_by_tags(self) -> None:
        # One action carries both filtered tags; the tag join yields a row per matching tag, so
        # without .distinct() it would appear (and count) twice. The untagged action guards that
        # the filter actually excludes non-matches.
        tagged = Action.objects.create(team=self.team, name="tagged action")
        Action.objects.create(team=self.team, name="untagged action")
        for name in ["billing", "beta"]:
            tag = Tag.objects.create(name=name, team_id=self.team.id)
            tagged.tagged_items.create(tag_id=tag.id)

        response = self.client.get(f'/api/projects/{self.team.id}/actions/?tags=["billing","beta"]')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([a["name"] for a in response.json()["results"]], ["tagged action"])
        self.assertEqual(response.json()["count"], 1)

    @parameterized.expand([("mixed_case", '["Billing"]'), ("upper_case_with_whitespace", '[" BILLING "]')])
    def test_listing_actions_tag_filter_matches_stored_tag_names(self, _name: str, tags: str) -> None:
        tagged = Action.objects.create(team=self.team, name="tagged action")
        Action.objects.create(team=self.team, name="untagged action")
        tagged.tagged_items.create(tag=Tag.objects.create(name="billing", team_id=self.team.id))

        response = self.client.get(f"/api/projects/{self.team.id}/actions/?tags={tags}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([a["name"] for a in response.json()["results"]], ["tagged action"])

    @parameterized.expand(
        [
            ("valid_field", "name", ["alpha", "beta", "gamma"]),
            # Non-whitelisted input is ignored rather than passed to order_by (no 500, no injection).
            ("rejected_field", "created_by__password", ["gamma", "alpha", "beta"]),
        ]
    )
    def test_listing_actions_ordering_is_whitelisted(
        self, _name: str, ordering: str, expected_names: list[str]
    ) -> None:
        base = datetime(2021, 1, 1, tzinfo=UTC)
        for index, name in enumerate(["gamma", "alpha", "beta"]):
            Action.objects.create(team=self.team, name=name, last_calculated_at=base - timedelta(minutes=index))

        response = self.client.get(f"/api/projects/{self.team.id}/actions/?ordering={ordering}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([a["name"] for a in response.json()["results"]], expected_names)

    def test_get_tags_returns_list(self):
        action = Action.objects.create(team=self.team, name="bla")
        tag = Tag.objects.create(name="random", team_id=self.team.id)
        action.tagged_items.create(tag_id=tag.id)

        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["tags"], ["random"])
        self.assertEqual(Action.objects.all().count(), 1)

    def test_create_action_with_tags(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            {"name": "Default", "tags": ["random", "hello"]},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(sorted(response.json()["tags"]), ["hello", "random"])
        self.assertEqual(Tag.objects.all().count(), 2)

    def test_update_action_tags(self):
        action = Action.objects.create(team_id=self.team.id, name="private dashboard")
        tag = Tag.objects.create(name="random", team_id=self.team.id)
        action.tagged_items.create(tag_id=tag.id)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/actions/{action.id}",
            {
                "name": "action new name",
                "tags": ["random", "hello"],
                "description": "Internal system metrics.",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(sorted(response.json()["tags"]), ["hello", "random"])

    def test_undefined_tags_allows_other_props_to_update(self):
        action = Action.objects.create(team_id=self.team.id, name="private action")
        tag = Tag.objects.create(name="random", team_id=self.team.id)
        action.tagged_items.create(tag_id=tag.id)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/actions/{action.id}",
            {"name": "action new name", "description": "Internal system metrics."},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["name"], "action new name")
        self.assertEqual(response.json()["description"], "Internal system metrics.")

    def test_empty_tags_clears_all_tags(self):
        action = Action.objects.create(team_id=self.team.id, name="private dashboard")
        tag = Tag.objects.create(name="random", team_id=self.team.id)
        action.tagged_items.create(tag_id=tag.id)

        self.assertEqual(Action.objects.all().count(), 1)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/actions/{action.id}",
            {
                "name": "action new name",
                "description": "Internal system metrics.",
                "tags": [],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["tags"], [])
        self.assertEqual(Tag.objects.all().count(), 0)

    def test_hard_deletion_is_forbidden(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            data={
                "name": "user signed up",
                "steps": [
                    {
                        "text": "sign up",
                        "selector": "div > button",
                        "url": "/signup",
                        "isNew": "asdf",
                    }
                ],
                "description": "Test description",
            },
            headers={"origin": "http://testserver"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        deletion_response = self.client.delete(f"/api/projects/{self.team.id}/actions/{response.json()['id']}")
        self.assertEqual(deletion_response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_create_action_in_specific_folder(self):
        """
        Verify that creating an Action with '_create_in_folder' stores its FileSystem entry
        under the specified folder.
        """
        # 1. Create an Action, passing `_create_in_folder`
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            data={
                "name": "user signed up in folder",
                "_create_in_folder": "Special Folder/Actions",
            },
            headers={"origin": "http://testserver"},
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        action_id = response.json()["id"]
        assert action_id is not None

        # 2. Verify the FileSystem entry
        from posthog.models.file_system.file_system import FileSystem

        fs_entry = FileSystem.objects.filter(team=self.team, ref=str(action_id), type="action").first()
        assert fs_entry is not None, "A FileSystem entry was not created for this Action."
        assert "Special Folder/Actions" in fs_entry.path, (
            f"Expected folder to include 'Special Folder/Actions' but got '{fs_entry.path}'."
        )

    def test_references_returns_insight_using_action(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        insight = Insight.objects.create(
            team=self.team,
            name="My insight",
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "ActionsNode", "id": action.id}],
                },
            },
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data) == 1
        assert data[0]["type"] == "insight"
        assert data[0]["name"] == "My insight"
        assert data[0]["id"] == str(insight.short_id)
        assert data[0]["url"] == f"/insights/{insight.short_id}"

    def test_references_returns_insight_with_legacy_filters(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        Insight.objects.create(
            team=self.team,
            name="Legacy insight",
            filters={"actions": [{"id": action.id, "type": "actions"}]},
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data) == 1
        assert data[0]["type"] == "insight"
        assert data[0]["name"] == "Legacy insight"

    def test_references_returns_experiment_using_action(self):
        from products.feature_flags.backend.models.feature_flag import FeatureFlag

        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        flag = FeatureFlag.objects.create(team=self.team, key="exp-flag", created_by=self.user)
        experiment_id = create_experiment(
            team_id=self.team.id,
            name="My experiment",
            created_by_id=self.user.id,
            feature_flag_id=flag.id,
            metrics=[
                {
                    "kind": "ExperimentTrendsQuery",
                    "count_query": {
                        "kind": "TrendsQuery",
                        "series": [{"kind": "ActionsNode", "id": action.id}],
                    },
                }
            ],
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data) == 1
        assert data[0]["type"] == "experiment"
        assert data[0]["name"] == "My experiment"
        assert data[0]["url"] == f"/experiments/{experiment_id}"
        assert data[0]["created_by"] == UserBasicSerializer(self.user).data

    def test_references_returns_cohort_using_action(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        cohort = Cohort.objects.create(
            team=self.team,
            name="My cohort",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {
                                    "type": "behavioral",
                                    "event_type": "actions",
                                    "key": action.id,
                                }
                            ],
                        }
                    ],
                }
            },
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data) == 1
        assert data[0]["type"] == "cohort"
        assert data[0]["name"] == "My cohort"
        assert data[0]["url"] == f"/cohorts/{cohort.id}"

    def test_references_returns_hog_function_using_action(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        hf = HogFunction.objects.create(
            team=self.team,
            name="My destination",
            filters={"actions": [{"id": str(action.id), "type": "actions"}]},
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data) == 1
        assert data[0]["type"] == "hog_function"
        assert data[0]["name"] == "My destination"
        assert data[0]["url"] == f"/functions/{hf.id}"

    def test_references_returns_empty_list_when_no_references(self):
        action = Action.objects.create(team=self.team, name="orphan action", steps_json=[{"event": "$pageview"}])
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    def test_references_does_not_return_deleted_insights(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        Insight.objects.create(
            team=self.team,
            name="Deleted insight",
            deleted=True,
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "ActionsNode", "id": action.id}],
                },
            },
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    def test_references_does_not_return_deleted_experiments(self):
        from products.feature_flags.backend.models.feature_flag import FeatureFlag

        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        flag = FeatureFlag.objects.create(team=self.team, key="deleted-exp-flag", created_by=self.user)
        create_experiment(
            team_id=self.team.id,
            name="Deleted experiment",
            created_by_id=self.user.id,
            feature_flag_id=flag.id,
            deleted=True,
            metrics=[
                {
                    "kind": "ExperimentTrendsQuery",
                    "count_query": {
                        "kind": "TrendsQuery",
                        "series": [{"kind": "ActionsNode", "id": action.id}],
                    },
                }
            ],
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    def test_references_does_not_return_deleted_cohorts(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        Cohort.objects.create(
            team=self.team,
            name="Deleted cohort",
            deleted=True,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {
                                    "type": "behavioral",
                                    "event_type": "actions",
                                    "key": action.id,
                                }
                            ],
                        }
                    ],
                }
            },
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    def test_references_does_not_return_deleted_hog_functions(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        HogFunction.objects.create(
            team=self.team,
            name="Deleted destination",
            deleted=True,
            filters={"actions": [{"id": str(action.id), "type": "actions"}]},
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    def test_references_matches_action_id_stored_as_string(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        hf = HogFunction.objects.create(
            team=self.team,
            name="String ID destination",
            filters={"actions": [{"id": str(action.id), "type": "actions"}]},
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data) == 1
        assert data[0]["type"] == "hog_function"
        assert data[0]["id"] == str(hf.id)

    def test_references_leaves_out_resources_the_viewer_cannot_see(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        query = {
            "kind": "DataTableNode",
            "source": {"kind": "TrendsQuery", "series": [{"kind": "ActionsNode", "id": action.id}]},
        }
        visible = Insight.objects.create(team=self.team, name="Visible insight", query=query)
        hidden = Insight.objects.create(team=self.team, name="Hidden insight", query=query)
        create_access_control(team_id=self.team.id, resource="insight", resource_id=str(hidden.id), access_level="none")
        denied_environment = Team.objects.create(organization=self.organization, project=self.team.project)
        Cohort.objects.create(
            team=denied_environment,
            name="Cohort in a denied environment",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [{"type": "behavioral", "event_type": "actions", "key": action.id}],
                        }
                    ],
                }
            },
        )
        create_access_control(
            team_id=denied_environment.id,
            resource="project",
            resource_id=str(denied_environment.id),
            access_level="none",
        )
        member = self._create_user("member@posthog.com", level=OrganizationMembership.Level.MEMBER)
        self.client.force_login(member)

        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [(ref["type"], ref["id"]) for ref in response.json()] == [("insight", visible.short_id)]

    def test_references_does_not_return_other_team_resources(self):
        action = Action.objects.create(team=self.team, name="test action", steps_json=[{"event": "$pageview"}])
        other_team = Team.objects.create(organization=self.organization)
        Insight.objects.create(
            team=other_team,
            name="Other team insight",
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "ActionsNode", "id": action.id}],
                },
            },
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/{action.id}/references/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    def test_include_reference_count_param_adds_count_to_list(self):
        action = Action.objects.create(team=self.team, name="action with refs", steps_json=[{"event": "$pageview"}])
        Insight.objects.create(
            team=self.team,
            name="Referencing insight",
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "ActionsNode", "id": action.id}],
                },
            },
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/?include_reference_count=1")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        action_result = next(r for r in results if r["id"] == action.id)
        assert action_result["reference_count"] == 1

    def test_list_without_include_reference_count_omits_count(self):
        Action.objects.create(team=self.team, name="some action", steps_json=[{"event": "$pageview"}])
        response = self.client.get(f"/api/projects/{self.team.id}/actions/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) > 0
        for result in results:
            assert "reference_count" not in result

    def test_include_reference_count_returns_correct_counts_for_multiple_actions(self):
        action_with_refs = Action.objects.create(
            team=self.team, name="action with refs", steps_json=[{"event": "$pageview"}]
        )
        action_without_refs = Action.objects.create(
            team=self.team, name="action without refs", steps_json=[{"event": "$pageleave"}]
        )
        Insight.objects.create(
            team=self.team,
            name="Referencing insight",
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "ActionsNode", "id": action_with_refs.id}],
                },
            },
        )
        response = self.client.get(f"/api/projects/{self.team.id}/actions/?include_reference_count=1")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        counts = {r["id"]: r["reference_count"] for r in results}
        assert counts[action_with_refs.id] == 1
        assert counts[action_without_refs.id] == 0

    def test_include_reference_count_counts_across_all_resource_types(self):
        from products.feature_flags.backend.models.feature_flag import FeatureFlag

        action = Action.objects.create(team=self.team, name="widely used action", steps_json=[{"event": "$pageview"}])

        Insight.objects.create(
            team=self.team,
            name="Insight ref",
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "ActionsNode", "id": action.id}],
                },
            },
        )

        flag = FeatureFlag.objects.create(team=self.team, key="bulk-count-flag", created_by=self.user)
        create_experiment(
            team_id=self.team.id,
            name="Experiment ref",
            created_by_id=self.user.id,
            feature_flag_id=flag.id,
            metrics=[
                {
                    "kind": "ExperimentTrendsQuery",
                    "count_query": {
                        "kind": "TrendsQuery",
                        "series": [{"kind": "ActionsNode", "id": action.id}],
                    },
                }
            ],
        )

        Cohort.objects.create(
            team=self.team,
            name="Cohort ref",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {
                                    "type": "behavioral",
                                    "event_type": "actions",
                                    "key": action.id,
                                }
                            ],
                        }
                    ],
                }
            },
        )

        HogFunction.objects.create(
            team=self.team,
            name="Hog function ref",
            filters={"actions": [{"id": str(action.id), "type": "actions"}]},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/actions/?include_reference_count=1")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        action_result = next(r for r in results if r["id"] == action.id)
        assert action_result["reference_count"] == 4


class TestActionBulkUpdateTags(APILicensedTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

    def test_only_actions_the_user_may_edit_change(self):
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "")
        base = datetime(2021, 1, 1, tzinfo=UTC)
        editable = Action.objects.create(team=self.team, name="editable", created_by=other, last_calculated_at=base)
        read_only = Action.objects.create(
            team=self.team, name="read only", created_by=other, last_calculated_at=base - timedelta(minutes=1)
        )
        create_access_control(
            team_id=self.team.id, resource="action", resource_id=str(read_only.id), access_level="viewer"
        )
        missing_id = read_only.id + 1000

        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/bulk_update_tags/",
            {"ids": [missing_id, read_only.id, editable.id], "action": "add", "tags": ["Billing"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {
            "updated": [{"id": editable.id, "tags": ["billing"]}],
            "skipped": [
                {"id": read_only.id, "reason": "Not found or no edit access"},
                {"id": missing_id, "reason": "Not found or no edit access"},
            ],
        }
        assert list(read_only.tagged_items.all()) == []


class TestActionStepRegexValidation(SimpleTestCase):
    @parameterized.expand(
        [
            (f"{field}_{case}", field, matching, value, expect_valid)
            for field in ("url", "href", "text")
            for case, matching, value, expect_valid in (
                ("trailing_backslash", "regex", "/pricing/\\d+\\", False),
                # Python's re accepts a lookahead, so this case fails if the check stops using RE2.
                ("lookahead", "regex", "/pricing/(?=annual)", False),
                ("valid_regex", "regex", "/pricing/\\d+", True),
                ("contains_is_not_a_regex", "contains", "/pricing/\\d+\\", True),
            )
        ]
    )
    def test_validates_step_regex(self, _name: str, field: str, matching: str, value: str, expect_valid: bool) -> None:
        steps = [{"event": "$autocapture", field: value, f"{field}_matching": matching}]
        if expect_valid:
            self.assertEqual(ActionSerializer().validate_steps(steps), steps)
        else:
            with self.assertRaisesMessage(ValidationError, "Invalid regular expression"):
                ActionSerializer().validate_steps(steps)


class TestActionStepSelectorLength(SimpleTestCase):
    @parameterized.expand([("at_limit", MAX_SELECTOR_LENGTH, True), ("over_limit", MAX_SELECTOR_LENGTH + 1, False)])
    def test_validates_selector_length(self, _name: str, length: int, expect_valid: bool) -> None:
        steps = [{"event": "$autocapture", "selector": "a" * length}]
        if expect_valid:
            self.assertEqual(ActionSerializer().validate_steps(steps), steps)
        else:
            with self.assertRaises(ValidationError) as context:
                ActionSerializer().validate_steps(steps)
            self.assertEqual(context.exception.get_codes(), ["max_length"])


class TestSelectorWarning(SimpleTestCase):
    @parameterized.expand(
        [
            ("class_then_attribute", '.btn[ng-disabled="true"]'),
            ("compound_attributes", '[type="button"][ng-click="save()"]'),
            ("descendant", "form button.btn"),
            ("plain_tag", "div > button"),
        ]
    )
    def test_no_warning_for_matchable_selector(self, _name: str, selector: str) -> None:
        assert ActionStepJSONSerializer().get_selector_warning({"selector": selector}) is None

    def test_warns_for_selector_that_never_matches(self) -> None:
        # Pseudo-class selectors are unsupported and compile to a regex that matches nothing.
        assert ActionStepJSONSerializer().get_selector_warning({"selector": "input:disabled"}) is not None

    def test_no_warning_without_selector(self) -> None:
        assert ActionStepJSONSerializer().get_selector_warning({}) is None


class TestActionPropertyAccessControl(APIBaseTest):
    SALARY = {"key": "salary", "type": "person", "value": 1, "operator": "exact"}
    PLAN = {"key": "plan", "type": "person", "value": "pro", "operator": "exact"}

    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        definition = PropertyDefinition.objects.create(
            team=self.team, name="salary", property_type="String", type=PropertyDefinition.Type.PERSON
        )
        create_property_access_control(
            team_id=self.team.pk, property_definition_id=definition.id, access_level=PropertyAccessLevel.NONE.value
        )

    @parameterized.expand(
        [
            ("hidden_person_property", [SALARY], 400),
            ("sql_expression", [{"key": "1 = 1", "type": "hogql"}], 400),
            ("readable_person_property", [PLAN], 201),
            ("unparseable_step_filter", [{"key": "$ip", "type": "event", "operator": "exact"}], 400),
        ]
    )
    def test_create_action_with_step_filters(self, _name, properties, expected):
        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            {"name": "visits", "steps": [{"event": "$pageview", "properties": properties}]},
            format="json",
        )

        assert response.status_code == expected, response.json()
        if expected == 400:
            assert response.json()["code"] == "restricted_property"

    @parameterized.expand(
        [
            ("rename_keeping_the_steps", {"name": "renamed"}, 200),
            ("resend_the_same_steps", {"steps": [{"event": "$pageview", "properties": [SALARY]}]}, 200),
            (
                "change_a_hidden_filter_value_from_one_to_true",
                {"steps": [{"event": "$pageview", "properties": [{**SALARY, "value": True}]}]},
                400,
            ),
            (
                "editor_resends_the_steps_with_unused_matching_cleared",
                {"name": "renamed", "steps": [{"event": "$pageview", "properties": [SALARY], "url_matching": None}]},
                200,
            ),
            ("remove_the_hidden_property", {"steps": [{"event": "$pageview", "properties": [PLAN]}]}, 200),
            (
                "add_a_step_next_to_the_hidden_property",
                {"steps": [{"event": "$pageview", "properties": [SALARY]}, {"event": "$identify"}]},
                400,
            ),
        ]
    )
    def test_edit_action_that_already_uses_a_hidden_property(self, _name, data, expected):
        action = Action.objects.create(
            team=self.team, name="earners", steps_json=[{"event": "$pageview", "properties": [self.SALARY]}]
        )

        response = self.client.patch(f"/api/projects/{self.team.id}/actions/{action.id}/", data, format="json")

        assert response.status_code == expected, response.json()
        if expected == 400:
            assert response.json()["code"] == "restricted_property"

    @parameterized.expand(
        [("without_cohort_read", ["action:write"], False), ("with_cohort_read", ["action:write", "cohort:read"], True)]
    )
    def test_refusal_names_a_cohort_only_to_a_token_that_can_read_cohorts(self, _name, scopes, names_shown):
        earners = Cohort.objects.create(
            team=self.team,
            name="earners",
            filters={"properties": {"type": "AND", "values": [{"type": "AND", "values": [self.SALARY]}]}},
        )
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.id}/actions/",
            {
                "name": "visits",
                "steps": [{"event": "$pageview", "properties": [{"key": "id", "type": "cohort", "value": earners.pk}]}],
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        assert response.json()["code"] == "restricted_property", response.json()
        assert f"ID {earners.pk}" in response.json()["detail"]
        assert ("earners" in response.json()["detail"]) == names_shown

    def test_edit_clean_action_to_filter_on_a_cohort_with_hidden_criteria(self):
        action = Action.objects.create(team=self.team, name="visits", steps_json=[{"event": "$pageview"}])
        earners = Cohort.objects.create(
            team=self.team,
            name="earners",
            filters={"properties": {"type": "AND", "values": [{"type": "AND", "values": [self.SALARY]}]}},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/actions/{action.id}/",
            {"steps": [{"event": "$pageview", "properties": [{"key": "id", "type": "cohort", "value": earners.pk}]}]},
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert response.json()["code"] == "restricted_property"

    def test_edit_clean_action_to_add_a_hidden_property(self):
        action = Action.objects.create(team=self.team, name="visits", steps_json=[{"event": "$pageview"}])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/actions/{action.id}/",
            {"steps": [{"event": "$pageview", "properties": [self.SALARY]}]},
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert "salary" in response.json()["detail"]
        action.refresh_from_db()
        assert action.steps_json == [{"event": "$pageview"}]
