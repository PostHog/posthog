"""The per-team organization entry the Go ai-gateway reads for org-wallet admission."""

import json
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.db import OperationalError
from django.test import override_settings

from parameterized import parameterized

from posthog.models.organization import Organization
from posthog.models.team.team import Team
from posthog.redis import get_client
from posthog.storage.team_llm_gateway_org_cache import (
    LLM_GATEWAY_ORG_CACHE_EXPIRY_SORTED_SET,
    LLM_GATEWAY_ORG_WALLET_FLAG,
    LLMGatewayOrgFlagUnknown,
    _batch_load_llm_gateway_org,
    clear_team_llm_gateway_org_cache,
    get_team_llm_gateway_org,
    llm_gateway_org_flag,
    refresh_expiring_caches,
    team_llm_gateway_org_hypercache,
    update_organization_llm_gateway_org_cache,
    update_team_llm_gateway_org_cache,
)
from posthog.tasks.team_llm_gateway_org import (
    update_organization_llm_gateway_org_cache_task,
    update_team_llm_gateway_org_cache_task,
)

GATEWAY_REDIS = "redis://localhost:6379/1"
PERIOD = ["2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z"]


def org_wallet_flag(*organizations: Organization):
    on = {str(organization.id) for organization in organizations}

    def feature_enabled(key: str, distinct_id: str, groups: dict[str, str] | None = None, **kwargs: Any) -> bool:
        return key == LLM_GATEWAY_ORG_WALLET_FLAG and (groups or {}).get("organization") in on

    return patch("posthoganalytics.feature_enabled", side_effect=feature_enabled)


def no_flag_answer(*, definitions_loaded: bool):
    """Local evaluation answers None, on cloud, with PostHog's flag definitions loaded or not."""
    module = "posthog.storage.team_llm_gateway_org_cache"
    stack = ExitStack()
    stack.enter_context(patch("posthoganalytics.feature_enabled", return_value=None))
    stack.enter_context(patch(f"{module}._flag_definitions_loaded", return_value=definitions_loaded))
    stack.enter_context(patch(f"{module}.is_cloud", return_value=True))
    return stack


def database_error():
    """Every read of the organization fails, as during a database failover."""
    module = "posthog.storage.team_llm_gateway_org_cache"
    return patch(f"{module}.Organization.objects.only", side_effect=OperationalError("connection lost"))


class TestLLMGatewayOrgEntry(BaseTest):
    def setUp(self):
        super().setUp()
        flag = org_wallet_flag(self.organization)
        flag.start()
        self.addCleanup(flag.stop)
        self.organization.usage = {
            "period": PERIOD,
            "billing_status_computed_at": "2026-11-02T10:00:00+00:00",
            "ai_low_balance_threshold_usd": "5.50",
            "ai_automatic_reload_enabled": True,
            "subscription_past_due_since": "2026-11-03T14:22:05Z",
        }
        self.organization.customer_trust_scores = {"ai_credits": 10}
        self.organization.has_active_subscription = True
        self.organization.save()

    def _expected(self, team: Team) -> dict:
        return {
            "version": 1,
            "team_id": team.id,
            "settings_computed_at": "2026-11-02T10:00:00+00:00",
            "organization_id": str(self.organization.id),
            "billing_period": {"start": PERIOD[0], "end": PERIOD[1]},
            "ai_low_balance_threshold_micros": 5_500_000,
            "ai_automatic_reload_enabled": True,
            "customer_trust_scores": {"ai_credits": 10},
            "subscription_past_due_since": "2026-11-03T14:22:05Z",
            "has_active_subscription": True,
        }

    def test_the_entry_carries_the_organization_and_its_settings(self):
        update_team_llm_gateway_org_cache(self.team)

        entry = get_team_llm_gateway_org(self.team)

        assert entry == self._expected(self.team)
        assert json.loads(json.dumps(entry)) == entry

    def test_an_organization_without_settings_has_nulls(self):
        self.organization.usage = None
        self.organization.customer_trust_scores = {}
        self.organization.has_active_subscription = None
        self.organization.save()

        update_team_llm_gateway_org_cache(self.team)

        assert get_team_llm_gateway_org(self.team) == {
            "version": 1,
            "team_id": self.team.id,
            "settings_computed_at": None,
            "organization_id": str(self.organization.id),
            "billing_period": None,
            "ai_low_balance_threshold_micros": None,
            "ai_automatic_reload_enabled": False,
            "customer_trust_scores": {},
            "subscription_past_due_since": None,
            "has_active_subscription": False,
        }

    def test_an_organization_update_rewrites_every_team(self):
        other = Team.objects.create(organization=self.organization, name="Second")
        clear_team_llm_gateway_org_cache(self.team, kinds=["redis"])

        written = update_organization_llm_gateway_org_cache(self.organization.id)

        assert written == 2
        assert get_team_llm_gateway_org(self.team) == self._expected(self.team)
        assert get_team_llm_gateway_org(other) == self._expected(other)

    def test_a_missing_entry_loads_from_the_database(self):
        clear_team_llm_gateway_org_cache(self.team, kinds=["redis"])

        assert get_team_llm_gateway_org(self.team) == self._expected(self.team)

    def test_the_batch_loader_reads_each_organization_once(self):
        other = Team.objects.create(organization=self.organization, name="Second")

        with self.assertNumQueries(1):
            entries = _batch_load_llm_gateway_org([self.team, other])

        assert entries == {self.team.id: self._expected(self.team), other.id: self._expected(other)}

    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    def test_the_backfill_writes_every_team(self):
        clear_team_llm_gateway_org_cache(self.team, kinds=["redis"])

        call_command("warm_llm_gateway_org_cache", "--no-stagger", stdout=MagicMock())

        raw = team_llm_gateway_org_hypercache.cache_client.get(team_llm_gateway_org_hypercache.get_cache_key(self.team))
        assert json.loads(raw) == self._expected(self.team)

    @parameterized.expand(
        [
            ("team", lambda test: update_team_llm_gateway_org_cache(test.team)),
            ("organization", lambda test: update_organization_llm_gateway_org_cache(test.organization.id)),
            ("backfill", lambda test: call_command("warm_llm_gateway_org_cache", "--no-stagger", stdout=MagicMock())),
        ]
    )
    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    def test_an_organization_without_the_flag_keeps_its_entry_as_written(
        self, _name: str, write: Callable[["TestLLMGatewayOrgEntry"], object]
    ):
        update_team_llm_gateway_org_cache(self.team)
        self.organization.usage = {**(self.organization.usage or {}), "ai_low_balance_threshold_usd": "9.00"}
        self.organization.save()

        with org_wallet_flag():
            write(self)

        raw = team_llm_gateway_org_hypercache.cache_client.get(team_llm_gateway_org_hypercache.get_cache_key(self.team))
        assert json.loads(raw) == self._expected(self.team)

    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    def test_the_refresh_stops_picking_a_team_without_the_flag(self):
        update_team_llm_gateway_org_cache(self.team)
        markers = get_client(team_llm_gateway_org_hypercache.redis_url)
        member = str(team_llm_gateway_org_hypercache.get_cache_identifier(self.team))
        assert markers.zscore(LLM_GATEWAY_ORG_CACHE_EXPIRY_SORTED_SET, member) is not None

        with org_wallet_flag():
            refresh_expiring_caches(ttl_threshold_hours=24 * 8)

        assert markers.zscore(LLM_GATEWAY_ORG_CACHE_EXPIRY_SORTED_SET, member) is None
        raw = team_llm_gateway_org_hypercache.cache_client.get(team_llm_gateway_org_hypercache.get_cache_key(self.team))
        assert json.loads(raw) == self._expected(self.team)

    @parameterized.expand(
        [
            ("flag_definitions_not_loaded", lambda: no_flag_answer(definitions_loaded=False), LLMGatewayOrgFlagUnknown),
            ("database_error", database_error, OperationalError),
        ]
    )
    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    def test_a_read_with_no_answer_changes_nothing_and_fails(self, _name, failure, organization_error):
        update_team_llm_gateway_org_cache(self.team)
        markers = get_client(team_llm_gateway_org_hypercache.redis_url)
        member = str(team_llm_gateway_org_hypercache.get_cache_identifier(self.team))
        marker = markers.zscore(LLM_GATEWAY_ORG_CACHE_EXPIRY_SORTED_SET, member)
        self.organization.usage = {**(self.organization.usage or {}), "ai_low_balance_threshold_usd": "9.00"}
        self.organization.save()

        with failure():
            assert update_team_llm_gateway_org_cache(self.team) is False
            with self.assertRaises(organization_error):
                update_organization_llm_gateway_org_cache(self.organization.id)

        assert markers.zscore(LLM_GATEWAY_ORG_CACHE_EXPIRY_SORTED_SET, member) == marker
        raw = team_llm_gateway_org_hypercache.cache_client.get(team_llm_gateway_org_hypercache.get_cache_key(self.team))
        assert json.loads(raw) == self._expected(self.team)

    def test_loaded_definitions_without_the_flag_read_as_off(self):
        with no_flag_answer(definitions_loaded=True):
            assert llm_gateway_org_flag(self.organization.id) is False


class TestLLMGatewayOrgProjectionTask(BaseTest):
    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    def test_a_redis_failure_retries_the_organization(self):
        with patch(
            "posthog.tasks.team_llm_gateway_org.update_organization_llm_gateway_org_cache",
            side_effect=[ConnectionError("redis went away"), 2],
        ) as project:
            result = update_organization_llm_gateway_org_cache_task.apply(args=[str(self.organization.id)], throw=False)

        assert (project.call_count, result.successful()) == (2, True)

    def test_a_team_whose_entry_was_not_written_tries_again(self):
        # A new team has no expiry marker, so the hourly refresh never picks it up.
        with patch(
            "posthog.tasks.team_llm_gateway_org.update_team_llm_gateway_org_cache", side_effect=[False, True]
        ) as write:
            result = update_team_llm_gateway_org_cache_task.apply(args=[self.team.id], throw=False)

        assert (write.call_count, result.successful()) == (2, True)


class TestLLMGatewayOrgSignals(BaseTest):
    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    @patch("posthog.tasks.team_llm_gateway_org.update_team_llm_gateway_org_cache_task.delay")
    def test_a_new_team_gets_its_entry(self, delay: MagicMock) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            team = Team.objects.create(organization=self.organization, name="New")

        delay.assert_called_once_with(team.id, moved=False)

    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    @patch("posthog.tasks.team_llm_gateway_org.update_team_llm_gateway_org_cache_task.delay")
    def test_saving_an_existing_team_changes_nothing(self, delay: MagicMock):
        with self.captureOnCommitCallbacks(execute=True):
            self.team.name = "Renamed"
            self.team.save()

        delay.assert_not_called()

    @parameterized.expand(
        [
            ("destination_on", False, True),
            ("destination_off_existing_entry", True, False),
            ("destination_off_no_entry", False, False),
        ]
    )
    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    def test_a_team_moved_to_another_organization_gets_its_entry(
        self, _name: str, existing_entry: bool, destination_enabled: bool
    ) -> None:
        other = Organization.objects.create(name="Other")
        team = Team.objects.get(id=self.team.id)
        clear_team_llm_gateway_org_cache(team, kinds=["redis"])
        if existing_entry:
            with org_wallet_flag(self.organization):
                assert update_team_llm_gateway_org_cache(team)

        with (
            org_wallet_flag(other) if destination_enabled else org_wallet_flag(),
            patch.object(update_team_llm_gateway_org_cache_task, "delay", update_team_llm_gateway_org_cache_task.run),
            self.captureOnCommitCallbacks(execute=True),
        ):
            team.organization_id = other.id
            team.save()

        entry, _ = team_llm_gateway_org_hypercache.peek_from_cache_with_source(team)
        if existing_entry or destination_enabled:
            assert entry is not None
            assert entry["organization_id"] == str(other.id)
        else:
            assert entry is None

    @override_settings(AI_GATEWAY_REDIS_URL=GATEWAY_REDIS)
    def test_a_deleted_team_loses_its_entry(self):
        team = Team.objects.create(organization=self.organization, name="Doomed")
        update_team_llm_gateway_org_cache(team)
        key = team_llm_gateway_org_hypercache.get_cache_key(team)

        team.delete()

        assert team_llm_gateway_org_hypercache.cache_client.get(key) is None
