from collections.abc import Mapping
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

from posthog.test.base import APIBaseTest
from unittest.mock import PropertyMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.models import PersonalAPIKey, Team, User
from posthog.models.personal_api_key import hash_key_value

from products.access_control.backend.facade.testing import create_access_control
from products.signals.backend.facade.inbox_status import InboxSetupState
from products.today.backend.admin import SeasonalCampaignItemForm
from products.today.backend.logic.seasonal_checklist import InvalidActionSettings, parse_action_settings
from products.today.backend.logic.seasonal_rules import Facts, RuleResult, declared_facts, evaluate, select
from products.today.backend.models import SeasonalCampaign, SeasonalCampaignItem

BOTH_FLAGS = frozenset({"today-rail-nav", "today-seasonal-checklist"})


def make_campaign(**overrides: object) -> SeasonalCampaign:
    fields: dict[str, object] = {
        "key": "winter-2026",
        "is_active": True,
        "title": "Before you log off",
        "description": "Things to set up before a break.",
        "bubble": "4 things before you log off",
        "done_title": "You're all set",
        "done_description": "Enjoy the break.",
        "accessories": ["xmas-hat"],
        **overrides,
    }
    return SeasonalCampaign.objects.create(**fields)


def add_item(campaign: SeasonalCampaign, key: str, order: int, settings: object, rule: str = "always") -> None:
    SeasonalCampaignItem.objects.create(
        campaign=campaign,
        key=key,
        order=order,
        rule=rule,
        title=f"Item {key}",
        description="Why it matters.",
        icon="bell",
        action_kind="ask_ai",
        action_settings=settings,
    )


class TestSeasonalChecklistAPI(APIBaseTest):
    def _get(self, flags: frozenset[str]):
        with patch(
            "products.today.backend.feature_flags.feature_enabled_or_false",
            side_effect=lambda flag, *args, **kwargs: flag in flags,
        ):
            return self.client.get(f"/api/projects/{self.team.id}/today/seasonal_checklist/")

    def test_returns_the_active_campaign_with_ordered_items_and_skips_broken_ones(self) -> None:
        campaign = make_campaign()
        add_item(campaign, "second", 2, {"prompt": "Set up an alert"})
        add_item(campaign, "broken", 1, {"prompt": ""})
        add_item(campaign, "first", 0, {"prompt": "Connect Slack"})
        add_item(campaign, "errors", 3, {"prompt": "Alert on new errors"}, rule="error_alerts")

        response = self._get(BOTH_FLAGS)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["campaign"] == "winter-2026"
        assert body["accessories"] == ["xmas-hat"]
        assert [(item["key"], item["action"], item["done"]) for item in body["items"]] == [
            ("first", {"kind": "ask_ai", "prompt": "Connect Slack", "path": None, "button_text": None}, None),
            ("second", {"kind": "ask_ai", "prompt": "Set up an alert", "path": None, "button_text": None}, None),
        ]

    @parameterized.expand(
        [
            ("browser session", None, ["flags", "first", "second"]),
            ("token without flag access", ["today:read"], ["first", "second"]),
            ("token with flag access", ["today:read", "feature_flag:read"], ["flags", "first", "second"]),
        ]
    )
    def test_shows_only_items_the_caller_may_read(
        self, _name: str, scopes: list[str] | None, expected: list[str]
    ) -> None:
        campaign = make_campaign()
        add_item(campaign, "flags", 0, {"prompt": "Review my flags"}, rule="flags_rollout")
        add_item(campaign, "first", 1, {"prompt": "Connect Slack"})
        add_item(campaign, "second", 2, {"prompt": "Set up an alert"})
        headers: dict[str, Any] = {}
        if scopes is not None:
            raw_key = "today_seasonal_key"
            PersonalAPIKey.objects.create(
                user=self.user, label="Today", secure_value=hash_key_value(raw_key), scopes=scopes
            )
            self.client.logout()
            headers["HTTP_AUTHORIZATION"] = f"Bearer {raw_key}"

        with (
            patch(
                "products.today.backend.feature_flags.feature_enabled_or_false",
                side_effect=lambda flag, *args, **kwargs: flag in BOTH_FLAGS,
            ),
            patch(
                "products.today.backend.logic.seasonal_rules.declared_facts",
                return_value={"feature_flags.has_partial_rollout": lambda team, user: True},
            ),
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/today/seasonal_checklist/", **headers)

        assert [item["key"] for item in response.json()["items"]] == expected

    def _environment(self) -> Team:
        return Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)

    def _get_items(self, team: Team, facts: Mapping[str, object], **headers: Any) -> list[str]:
        with (
            patch(
                "products.today.backend.feature_flags.feature_enabled_or_false",
                side_effect=lambda flag, *args, **kwargs: flag in BOTH_FLAGS,
            ),
            patch("products.today.backend.logic.seasonal_rules.declared_facts", return_value=facts),
            patch(
                "products.today.backend.logic.seasonal_rules.get_inbox_status",
                return_value=SimpleNamespace(setup_state=InboxSetupState.NOT_STARTED, can_configure=True),
            ),
        ):
            response = self.client.get(f"/api/projects/{team.id}/today/seasonal_checklist/", **headers)
        return [item["key"] for item in response.json()["items"]]

    @parameterized.expand([("denied on the project", "project"), ("denied on the environment", "environment")])
    def test_a_denial_on_either_team_hides_the_item_in_an_environment(self, _name: str, denied_on: str) -> None:
        campaign = make_campaign()
        add_item(campaign, "errors", 0, {"prompt": "Alert on new errors"}, rule="error_alerts")
        add_item(campaign, "first", 1, {"prompt": "Connect Slack"})
        add_item(campaign, "second", 2, {"prompt": "Set up an alert"})
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        environment = self._environment()
        denied_team = self.team if denied_on == "project" else environment
        create_access_control(team_id=denied_team.id, resource="error_tracking", access_level="none")
        member = User.objects.create_and_join(self.organization, "today-member@example.com", "password")
        self.client.force_login(member)

        items = self._get_items(environment, {"error_tracking.has_issues": lambda team, user: True})

        assert items == ["first", "second"]

    @parameterized.expand([("flags", "flags_rollout"), ("metric", "metric_alert")])
    def test_an_item_built_from_objects_follows_access_on_every_request(self, key: str, rule: str) -> None:
        campaign = make_campaign()
        add_item(campaign, key, 0, {"prompt": "Do it"}, rule=rule)
        add_item(campaign, "first", 1, {"prompt": "Connect Slack"})
        add_item(campaign, "second", 2, {"prompt": "Set up an alert"})
        visible = [True]
        facts = {"feature_flags.has_partial_rollout": lambda team, user: visible[0]}

        with patch.object(
            Facts, "recent_trends_insight_ids", new_callable=PropertyMock, side_effect=lambda: [1] if visible[0] else []
        ):
            before = self._get_items(self.team, facts)
            visible[0] = False
            after = self._get_items(self.team, facts)

        assert (before, after) == ([key, "first", "second"], ["first", "second"])

    @parameterized.expand(
        [
            ("key scoped to the project", ["today:read", "inbox:read"], True, ["scout", "first", "second"]),
            ("legacy task scope", ["today:read", "task:read"], True, ["scout", "first", "second"]),
            ("key scoped only to the environment", ["today:read", "inbox:read"], False, ["first", "second"]),
        ]
    )
    def test_the_scout_item_needs_access_to_the_owning_project(
        self, _name: str, scopes: list[str], include_project: bool, expected: list[str]
    ) -> None:
        campaign = make_campaign()
        add_item(campaign, "scout", 0, {"prompt": "Turn on a scout"}, rule="scout")
        add_item(campaign, "first", 1, {"prompt": "Connect Slack"})
        add_item(campaign, "second", 2, {"prompt": "Set up an alert"})
        environment = self._environment()
        raw_key = "today_scout_key"
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Today",
            secure_value=hash_key_value(raw_key),
            scopes=scopes,
            scoped_teams=[environment.id, self.team.id] if include_project else [environment.id],
        )
        self.client.logout()

        assert self._get_items(environment, {}, HTTP_AUTHORIZATION=f"Bearer {raw_key}") == expected

    def test_a_revoked_product_access_hides_a_cached_item(self) -> None:
        campaign = make_campaign()
        add_item(campaign, "errors", 0, {"prompt": "Alert on new errors"}, rule="error_alerts")
        add_item(campaign, "first", 1, {"prompt": "Connect Slack"})
        add_item(campaign, "second", 2, {"prompt": "Set up an alert"})
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "today-revoked@example.com", "password")
        self.client.force_login(member)
        facts = {"error_tracking.has_issues": lambda team, user: True}

        before = self._get_items(self.team, facts)
        create_access_control(team_id=self.team.id, resource="error_tracking", access_level="none")
        after = self._get_items(self.team, facts)

        assert (before, after) == (["errors", "first", "second"], ["first", "second"])

    def test_a_product_wide_flag_denial_leaves_the_rollout_check_to_object_access(self) -> None:
        campaign = make_campaign()
        add_item(campaign, "flags", 0, {"prompt": "Review my flags"}, rule="flags_rollout")
        add_item(campaign, "first", 1, {"prompt": "Connect Slack"})
        add_item(campaign, "second", 2, {"prompt": "Set up an alert"})
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        create_access_control(team_id=self.team.id, resource="feature_flag", access_level="none")
        member = User.objects.create_and_join(self.organization, "today-flags@example.com", "password")
        self.client.force_login(member)

        items = self._get_items(self.team, {"feature_flags.has_partial_rollout": lambda team, user: True})

        assert items == ["flags", "first", "second"]

    @parameterized.expand(
        [
            ("token without user access", ["today:read"], ["first", "second"]),
            ("token with user access", ["today:read", "user:read"], ["first", "second", "phone"]),
        ]
    )
    def test_the_phone_item_needs_user_read(self, _name: str, scopes: list[str], expected: list[str]) -> None:
        campaign = make_campaign()
        add_item(campaign, "first", 0, {"prompt": "Connect Slack"})
        add_item(campaign, "second", 1, {"prompt": "Set up an alert"})
        add_item(campaign, "phone", 2, {"prompt": "Connect the Claude app"}, rule="chat_connector")
        raw_key = "today_phone_key"
        PersonalAPIKey.objects.create(
            user=self.user, label="Today", secure_value=hash_key_value(raw_key), scopes=scopes
        )
        self.client.logout()

        assert self._get_items(self.team, {}, HTTP_AUTHORIZATION=f"Bearer {raw_key}") == expected

    @parameterized.expand(
        [
            ("no new navigation", frozenset({"today-seasonal-checklist"}), {}),
            ("no checklist flag", frozenset({"today-rail-nav"}), {}),
            ("inactive campaign", BOTH_FLAGS, {"is_active": False}),
            ("campaign not started", BOTH_FLAGS, {"starts_at": timedelta(days=1)}),
            ("campaign ended", BOTH_FLAGS, {"ends_at": timedelta(days=-1)}),
            ("one item left after the rules", BOTH_FLAGS, {"second_rule": "error_alerts"}),
        ]
    )
    def test_hides_the_checklist(self, _name: str, flags: frozenset[str], overrides: dict[str, object]) -> None:
        overrides = dict(overrides)
        second_rule = str(overrides.pop("second_rule", "always"))
        dates = {name: timezone.now() + value for name, value in overrides.items() if isinstance(value, timedelta)}
        campaign = make_campaign(**{**overrides, **dates})
        add_item(campaign, "first", 0, {"prompt": "Set up an alert"})
        add_item(campaign, "second", 1, {"prompt": "Alert on new errors"}, rule=second_rule)

        assert self._get(flags).status_code == status.HTTP_404_NOT_FOUND


class TestParseActionSettings(SimpleTestCase):
    @parameterized.expand(
        [
            ("unknown action", "send_fax", {"prompt": "x"}),
            ("empty prompt", "ask_ai", {"prompt": ""}),
            ("whitespace prompt", "ask_ai", {"prompt": "   "}),
            ("missing prompt", "ask_ai", {}),
            ("unknown setting", "ask_ai", {"prompt": "x", "url": "https://example.com"}),
            ("settings not an object", "ask_ai", ["x"]),
            ("page on another site", "open_page", {"path": "https://example.com/x", "label": "Open"}),
            ("protocol-relative page", "open_page", {"path": "//example.com/x", "label": "Open"}),
            ("page without a label", "open_page", {"path": "/error_tracking"}),
        ]
    )
    def test_rejects(self, _name: str, kind: str, settings: object) -> None:
        with self.assertRaises(InvalidActionSettings):
            parse_action_settings(kind, settings)


class TestSeasonalCampaignItemForm(SimpleTestCase):
    def test_admin_refuses_settings_the_handler_cannot_run(self) -> None:
        form = SeasonalCampaignItemForm(
            data={
                "order": 0,
                "key": "alerts",
                "title": "Get alerted",
                "description": "Why it matters.",
                "icon": "bell",
                "action_kind": "ask_ai",
                "action_settings": '{"prompt": ""}',
            },
            instance=SeasonalCampaignItem(campaign=SeasonalCampaign(key="winter-2026")),
        )

        assert not form.is_valid()
        assert "action_settings" in form.errors


def facts(**values: object) -> Facts:
    defaults: dict[str, object] = {
        "uses_error_tracking": False,
        "has_new_issue_alert": False,
        "viewed_trends_insight": False,
        "has_insight_alert": False,
        "inbox": SimpleNamespace(setup_state=InboxSetupState.NOT_STARTED, can_configure=True),
        "has_partial_rollout": False,
        "partial_rollouts_scheduled": False,
        "has_running_experiment": False,
        "has_chat_connector": False,
    }
    return cast(Facts, SimpleNamespace(**{**defaults, **values}))


def inbox(state: InboxSetupState, can_configure: bool = True) -> SimpleNamespace:
    return SimpleNamespace(setup_state=state, can_configure=can_configure)


class TestSeasonalRules(SimpleTestCase):
    @parameterized.expand(
        [
            ("always", {}, RuleResult(shown=True)),
            ("error_alerts", {}, RuleResult(shown=False)),
            ("error_alerts", {"uses_error_tracking": True}, RuleResult(shown=True, done=False)),
            (
                "error_alerts",
                {"uses_error_tracking": True, "has_new_issue_alert": True},
                RuleResult(shown=True, done=True),
            ),
            ("metric_alert", {"has_insight_alert": True}, RuleResult(shown=False)),
            ("metric_alert", {"viewed_trends_insight": True}, RuleResult(shown=True, done=False)),
            (
                "metric_alert",
                {"viewed_trends_insight": True, "has_insight_alert": True},
                RuleResult(shown=True, done=True),
            ),
            ("scout", {}, RuleResult(shown=True, done=False)),
            ("scout", {"inbox": inbox(InboxSetupState.ACTIVE)}, RuleResult(shown=True, done=True)),
            ("scout", {"inbox": inbox(InboxSetupState.AI_DISABLED)}, RuleResult(shown=False)),
            ("scout", {"inbox": inbox(InboxSetupState.NOT_STARTED, can_configure=False)}, RuleResult(shown=False)),
            ("flags_rollout", {}, RuleResult(shown=False)),
            ("flags_rollout", {"has_partial_rollout": True}, RuleResult(shown=True, done=False)),
            (
                "flags_rollout",
                {"has_partial_rollout": True, "partial_rollouts_scheduled": True},
                RuleResult(shown=True, done=True),
            ),
            ("running_experiments", {}, RuleResult(shown=False)),
            ("running_experiments", {"has_running_experiment": True}, RuleResult(shown=True)),
            ("chat_connector", {}, RuleResult(shown=True, done=False)),
            ("chat_connector", {"has_chat_connector": True}, RuleResult(shown=True, done=True)),
            ("a rule the code does not know", {}, RuleResult(shown=False)),
        ]
    )
    def test_rule(self, rule: str, values: dict[str, object], expected: RuleResult) -> None:
        assert evaluate(rule, facts(**values)) == expected

    def test_every_fact_the_rules_read_is_declared_by_its_product(self) -> None:
        assert set(declared_facts()) == {
            "error_tracking.has_issues",
            "error_tracking.has_new_issue_alert",
            "experiments.has_own_running_experiment",
            "feature_flags.has_partial_rollout",
            "feature_flags.partial_rollouts_scheduled",
        }


class TestSelect(SimpleTestCase):
    @parameterized.expand(
        [
            ("open items first, then done", [("a", True), ("b", None), ("c", False)], ["b", "c", "a"]),
            ("at most four items", [(key, None) for key in "abcde"], ["a", "b", "c", "d"]),
            (
                "done items never push out open ones",
                [("a", True), *[(key, None) for key in "bcde"]],
                ["b", "c", "d", "e"],
            ),
            ("one open item is not a checklist", [("a", None), ("b", True), ("c", True)], None),
            ("nothing shown", [], None),
        ]
    )
    def test_select(self, _name: str, candidates: list[tuple[str, bool | None]], expected: list[str] | None) -> None:
        picked = select(candidates)
        assert (None if picked is None else [key for key, _ in picked]) == expected
