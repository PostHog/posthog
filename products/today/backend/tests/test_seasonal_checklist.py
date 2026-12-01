from collections.abc import Mapping
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

from posthog.test.base import APIBaseTest
from unittest.mock import PropertyMock, patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.models import PersonalAPIKey, Team, User
from posthog.models.personal_api_key import hash_key_value

from products.access_control.backend.facade.testing import create_access_control
from products.signals.backend.facade.inbox_status import InboxSetupState
from products.today.backend.facade.contracts import SeasonalAction
from products.today.backend.facade.enums import HogAccessory, SeasonalActionKind, SeasonalItemIcon, SeasonalItemRule
from products.today.backend.logic.seasonal_campaigns import (
    CAMPAIGNS,
    Campaign,
    CampaignItem,
    active_campaign,
    resolve_action,
)
from products.today.backend.logic.seasonal_rules import Facts, RuleResult, ViewedInsight, evaluate, select

CHECKLIST_MODULE = "products.today.backend.logic.seasonal_checklist"

BOTH_FLAGS = frozenset({"today-rail-nav", "today-seasonal-checklist"})
NOW = datetime(2026, 12, 10, tzinfo=UTC)


def item(
    key: str, rule: SeasonalItemRule = SeasonalItemRule.ALWAYS, action: SeasonalAction | None = None
) -> CampaignItem:
    return CampaignItem(
        key=key,
        title=f"Item {key}",
        description="Why it matters.",
        icon=SeasonalItemIcon.BELL,
        rule=rule,
        action=action or SeasonalAction(kind=SeasonalActionKind.ASK_AI, prompt=f"Do {key}"),
    )


def make_campaign(
    *items: CampaignItem, starts_at: datetime = NOW - timedelta(days=1), ends_at: datetime = NOW + timedelta(days=1)
) -> Campaign:
    return Campaign(
        key="winter-2026",
        starts_at=starts_at,
        ends_at=ends_at,
        title="Before you log off",
        description="Things to set up before a break.",
        bubble="Before you log off",
        done_title="You're all set",
        done_description="Enjoy the break.",
        accessories=(HogAccessory.XMAS_HAT,),
        items=items,
    )


def serve(*items: CampaignItem):
    return patch(f"{CHECKLIST_MODULE}.active_campaign", return_value=make_campaign(*items))


R = SeasonalItemRule


class TestSeasonalChecklistAPI(APIBaseTest):
    def _get(self, flags: frozenset[str]):
        with patch(
            "products.today.backend.feature_flags.feature_enabled_or_false",
            side_effect=lambda flag, *args, **kwargs: flag in flags,
        ):
            return self.client.get(f"/api/projects/{self.team.id}/today/seasonal_checklist/")

    def test_returns_the_active_campaign_with_items_in_order(self) -> None:
        page = SeasonalAction(kind=SeasonalActionKind.OPEN_PAGE, path="/feature_flags", button_text="Review flags")

        with serve(item("first"), item("errors", R.ERROR_ALERTS), item("second"), item("page", action=page)):
            response = self._get(BOTH_FLAGS)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["campaign"] == "winter-2026"
        assert body["accessories"] == ["xmas-hat"]
        assert [(entry["key"], entry["action"], entry["done"]) for entry in body["items"]] == [
            ("first", {"kind": "ask_ai", "prompt": "Do first", "path": None, "button_text": None, "url": None}, None),
            ("second", {"kind": "ask_ai", "prompt": "Do second", "path": None, "button_text": None, "url": None}, None),
            (
                "page",
                {
                    "kind": "open_page",
                    "prompt": None,
                    "path": "/feature_flags",
                    "button_text": "Review flags",
                    "url": None,
                },
                None,
            ),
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
            patch.object(Facts, "has_own_active_flags", new_callable=PropertyMock, return_value=True),
            serve(item("flags", R.ACTIVE_FLAGS), item("first"), item("second")),
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/today/seasonal_checklist/", **headers)

        assert [entry["key"] for entry in response.json()["items"]] == expected

    def _environment(self) -> Team:
        return Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)

    def _get_items(
        self, team: Team, facts: Mapping[str, bool], items: tuple[CampaignItem, ...], **headers: Any
    ) -> list[str]:
        with (
            patch(
                "products.today.backend.feature_flags.feature_enabled_or_false",
                side_effect=lambda flag, *args, **kwargs: flag in BOTH_FLAGS,
            ),
            patch.multiple(Facts, **{name: PropertyMock(return_value=value) for name, value in facts.items()})
            if facts
            else nullcontext(),
            patch(
                "products.today.backend.logic.seasonal_rules.get_inbox_status",
                return_value=SimpleNamespace(setup_state=InboxSetupState.NOT_STARTED, can_configure=True),
            ),
            serve(*items),
        ):
            response = self.client.get(f"/api/projects/{team.id}/today/seasonal_checklist/", **headers)
        return [entry["key"] for entry in response.json()["items"]]

    @parameterized.expand([("denied on the project", "project"), ("denied on the environment", "environment")])
    def test_a_denial_on_either_team_hides_the_item_in_an_environment(self, _name: str, denied_on: str) -> None:
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        environment = self._environment()
        denied_team = self.team if denied_on == "project" else environment
        create_access_control(team_id=denied_team.id, resource="error_tracking", access_level="none")
        member = User.objects.create_and_join(self.organization, "today-member@example.com", "password")
        self.client.force_login(member)

        items = self._get_items(
            environment, {"uses_error_tracking": True}, (item("errors", R.ERROR_ALERTS), item("first"), item("second"))
        )

        assert items == ["first", "second"]

    def test_the_metric_item_follows_insight_access_on_every_request(self) -> None:
        campaign_items = (item("metric", R.METRIC_ALERT), item("first"), item("second"))
        visible = [True]

        with patch.object(
            Facts,
            "recent_trends_insights",
            new_callable=PropertyMock,
            side_effect=lambda: [ViewedInsight(id=1, short_id="abc123")] if visible[0] else [],
        ):
            before = self._get_items(self.team, {}, campaign_items)
            visible[0] = False
            after = self._get_items(self.team, {}, campaign_items)

        assert (before, after) == (["metric", "first", "second"], ["first", "second"])

    @parameterized.expand(
        [
            ("scout, key scoped to the project", R.SCOUT, ["inbox:read"], True, True),
            ("scout, legacy task scope", R.SCOUT, ["task:read"], True, True),
            ("scout, key scoped only to the environment", R.SCOUT, ["inbox:read"], False, False),
            ("flags, key scoped to the project", R.ACTIVE_FLAGS, ["feature_flag:read"], True, True),
            ("flags, key scoped only to the environment", R.ACTIVE_FLAGS, ["feature_flag:read"], False, False),
            ("errors, key scoped only to the environment", R.ERROR_ALERTS, ["error_tracking:read"], False, False),
            (
                "experiments, key scoped only to the environment",
                R.RUNNING_EXPERIMENTS,
                ["experiment:read"],
                False,
                False,
            ),
        ]
    )
    def test_a_project_owned_item_needs_access_to_the_owning_project(
        self, _name: str, rule: SeasonalItemRule, scopes: list[str], include_project: bool, shown: bool
    ) -> None:
        environment = self._environment()
        raw_key = "today_owned_key"
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Today",
            secure_value=hash_key_value(raw_key),
            scopes=["today:read", *scopes],
            scoped_teams=[environment.id, self.team.id] if include_project else [environment.id],
        )
        self.client.logout()
        facts = dict.fromkeys(("has_own_active_flags", "uses_error_tracking", "has_running_experiment"), True)

        items = self._get_items(
            environment,
            facts,
            (item("owned", rule), item("first"), item("second")),
            HTTP_AUTHORIZATION=f"Bearer {raw_key}",
        )

        assert items == (["owned", "first", "second"] if shown else ["first", "second"])

    @parameterized.expand(
        [
            ("token without user access", ["today:read"], ["first", "second"]),
            ("token with user access", ["today:read", "user:read"], ["first", "second", "phone"]),
        ]
    )
    def test_the_phone_item_needs_user_read(self, _name: str, scopes: list[str], expected: list[str]) -> None:
        raw_key = "today_phone_key"
        PersonalAPIKey.objects.create(
            user=self.user, label="Today", secure_value=hash_key_value(raw_key), scopes=scopes
        )
        self.client.logout()

        items = self._get_items(
            self.team,
            {},
            (item("first"), item("second"), item("phone", R.CHAT_CONNECTOR)),
            HTTP_AUTHORIZATION=f"Bearer {raw_key}",
        )

        assert items == expected

    @parameterized.expand(
        [
            ("no new navigation", frozenset({"today-seasonal-checklist"}), R.ALWAYS),
            ("no checklist flag", frozenset({"today-rail-nav"}), R.ALWAYS),
            ("one item left after the rules", BOTH_FLAGS, R.ERROR_ALERTS),
        ]
    )
    def test_hides_the_checklist(self, _name: str, flags: frozenset[str], second_rule: SeasonalItemRule) -> None:
        with serve(item("first"), item("second", second_rule)):
            assert self._get(flags).status_code == status.HTTP_404_NOT_FOUND

    def test_hides_the_checklist_when_no_campaign_is_active(self) -> None:
        with patch(f"{CHECKLIST_MODULE}.active_campaign", return_value=None):
            assert self._get(BOTH_FLAGS).status_code == status.HTTP_404_NOT_FOUND


class TestActiveCampaign(SimpleTestCase):
    @parameterized.expand(
        [
            ("before the start", NOW - timedelta(days=2), False),
            ("at the start", NOW - timedelta(days=1), True),
            ("during", NOW, True),
            ("at the end", NOW + timedelta(days=1), False),
        ]
    )
    def test_picks_the_campaign_whose_window_holds_now(self, _name: str, now: datetime, active: bool) -> None:
        campaign = make_campaign(item("first"))
        assert active_campaign(now, (campaign,)) == (campaign if active else None)


def campaign_facts(*insights: ViewedInsight) -> Facts:
    return cast(Facts, SimpleNamespace(user=SimpleNamespace(pk=2), recent_trends_insights=list(insights)))


def campaign_action(key: str, viewer: Facts) -> SeasonalAction:
    entry = next(entry for campaign in CAMPAIGNS for entry in campaign.items if entry.key == key)
    return resolve_action(entry, viewer)


class TestCampaigns(SimpleTestCase):
    @parameterized.expand(
        [
            ("viewed a trends insight", (ViewedInsight(id=1, short_id="abc123"),)),
            ("viewed no trends insight", ()),
        ]
    )
    def test_every_campaign_can_be_served(self, _name: str, insights: tuple[ViewedInsight, ...]) -> None:
        keys = [campaign.key for campaign in CAMPAIGNS]
        assert len(keys) == len(set(keys))
        for campaign in CAMPAIGNS:
            assert campaign.starts_at < campaign.ends_at, campaign.key
            item_keys = [entry.key for entry in campaign.items]
            assert len(item_keys) == len(set(item_keys)), campaign.key
            for entry in campaign.items:
                action = resolve_action(entry, campaign_facts(*insights))
                if action.kind == SeasonalActionKind.ASK_AI:
                    assert action.prompt and action.prompt.strip(), entry.key
                elif action.kind == SeasonalActionKind.OPEN_URL:
                    assert action.button_text, entry.key
                    assert action.url and action.url.startswith("https://posthog.com/"), entry.key
                else:
                    assert action.button_text, entry.key
                    assert action.path and action.path.startswith("/"), entry.key
                    assert not action.path.startswith("//") and "\\" not in action.path, entry.key

    @parameterized.expand(
        [
            ("metric opens the last viewed insight's alerts", "metric", "/insights/abc123/alerts"),
            (
                "experiments shows the person's running ones",
                "experiments",
                "/experiments?status=running&created_by_id=%5B2%5D",
            ),
            ("flags shows the person's active ones", "flags", "/feature_flags?active=true&created_by_id=%5B2%5D"),
            (
                "errors opens the alert wizard",
                "errors",
                "/error_tracking/configuration/alerting?wizard_step=destination",
            ),
        ]
    )
    def test_page_actions_open_a_filtered_view(self, _name: str, key: str, path: str) -> None:
        action = campaign_action(
            key, campaign_facts(ViewedInsight(id=1, short_id="abc123"), ViewedInsight(id=2, short_id="def456"))
        )
        assert (action.kind, action.path) == (SeasonalActionKind.OPEN_PAGE, path)

    def test_campaign_windows_do_not_overlap(self) -> None:
        ordered = sorted(CAMPAIGNS, key=lambda campaign: campaign.starts_at)
        assert all(a.ends_at <= b.starts_at for a, b in zip(ordered, ordered[1:]))


def facts(**values: object) -> Facts:
    defaults: dict[str, object] = {
        "uses_error_tracking": False,
        "has_new_issue_alert": False,
        "viewed_trends_insight": False,
        "has_insight_alert": False,
        "inbox": SimpleNamespace(setup_state=InboxSetupState.NOT_STARTED, can_configure=True),
        "has_own_active_flags": False,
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
            ("active_flags", {}, RuleResult(shown=False)),
            ("active_flags", {"has_own_active_flags": True}, RuleResult(shown=True)),
            ("running_experiments", {}, RuleResult(shown=False)),
            ("running_experiments", {"has_running_experiment": True}, RuleResult(shown=True)),
            ("chat_connector", {}, RuleResult(shown=True, done=False)),
            ("chat_connector", {"has_chat_connector": True}, RuleResult(shown=True, done=True)),
        ]
    )
    def test_rule(self, rule: SeasonalItemRule, values: dict[str, object], expected: RuleResult) -> None:
        assert evaluate(rule, facts(**values)) == expected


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
            ("one item is not a checklist", [("a", None)], None),
            ("done items count toward the minimum", [("a", True), ("b", None)], ["b", "a"]),
            ("a finished checklist still shows", [("a", True), ("b", True)], ["a", "b"]),
            ("nothing shown", [], None),
        ]
    )
    def test_select(self, _name: str, candidates: list[tuple[str, bool | None]], expected: list[str] | None) -> None:
        picked = select(candidates)
        assert (None if picked is None else [key for key, _ in picked]) == expected


TEAM = cast(Team, SimpleNamespace(id=1, pk=1, parent_team_id=None, parent_team=None))
USER = cast(User, SimpleNamespace(id=2, pk=2))
RULES_MODULE = "products.today.backend.logic.seasonal_rules"


class TestFacts(SimpleTestCase):
    @parameterized.expand(
        [
            ("enabled alert on new issues", True, ["issue_created"], True, True),
            ("native alerts switched off", True, ["issue_created"], False, False),
            ("disabled alert", False, ["issue_created"], True, False),
            ("alert on reopened issues only", True, ["issue_reopened"], True, False),
        ]
    )
    def test_has_new_issue_alert(
        self, _name: str, enabled: bool, triggers: list[str], native_on: bool, expected: bool
    ) -> None:
        with (
            patch(f"{RULES_MODULE}.list_alerts", return_value=[SimpleNamespace(enabled=enabled, triggers=triggers)]),
            patch(f"{RULES_MODULE}.native_alerts_enabled", return_value=native_on),
        ):
            assert Facts(TEAM, USER).has_new_issue_alert is expected


class TestOwnActiveFlags(APIBaseTest):
    def _flag(self, key: str, *, active: bool, author: User) -> None:
        self.client.force_login(author)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": key, "active": active, "filters": {"groups": [{"properties": [], "rollout_percentage": 50}]}},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    @parameterized.expand(
        [
            ("own active flag", True, True, True),
            ("own disabled flag", True, False, False),
            ("someone else's active flag", False, True, False),
        ]
    )
    def test_counts_only_active_flags_the_person_created(
        self, _name: str, own: bool, active: bool, expected: bool
    ) -> None:
        other = User.objects.create_and_join(self.organization, "today-flag-author@example.com", "password")
        self._flag("rollout", active=active, author=self.user if own else other)

        assert Facts(self.team, self.user).has_own_active_flags is expected

    def test_reads_the_owning_project_in_an_environment(self) -> None:
        environment = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        self._flag("rollout", active=True, author=self.user)

        assert Facts(environment, self.user).has_own_active_flags is True
