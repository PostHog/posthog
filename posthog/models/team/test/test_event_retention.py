from datetime import timedelta
from typing import cast
from uuid import UUID

from posthog.test.base import BaseTest

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.models.events_retention_config import TeamEventsRetentionConfig
from posthog.models.organization import Organization, ProductFeature
from posthog.models.team.event_retention import (
    events_retention_months_for_team,
    parse_events_feature_to_months,
    reconcile_organization_events_retention,
    should_delete_past_default_period,
)
from posthog.models.team.team import Team


class TestShouldDeletePastDefaultPeriod(SimpleTestCase):
    @parameterized.expand([("exempt_team", [7], False), ("other_team", [8], True)])
    @override_settings(EVENTS_DATA_RETENTION_ENFORCED=True)
    def test_an_exempt_team_never_deletes(self, _name: str, exempt_team_ids: list[int], expected: bool) -> None:
        team = Team(id=7, organization_id=UUID(int=0), event_retention_months=12)

        with override_settings(EVENTS_DELETION_EXEMPT_TEAM_IDS=exempt_team_ids):
            assert should_delete_past_default_period(team) is expected


class TestParseEventsFeatureToMonths:
    @parameterized.expand(
        [
            (None, 84),
            ({"limit": 1, "unit": "year"}, 12),
            ({"limit": 2, "unit": "years"}, 24),
            ({"limit": 5, "unit": "years"}, 60),
            ({"limit": 7, "unit": "years"}, 84),
            ({"limit": 10, "unit": "years"}, 120),
            ({"limit": 6, "unit": "months"}, 6),
            ({"limit": 18, "unit": "months"}, 18),
            ({"limit": 84, "unit": "months"}, 84),
            ({"limit": None, "unit": "years"}, 84),
            ({"limit": 1, "unit": "decades"}, 84),
            ({"limit": 90, "unit": "days"}, 84),
            ({"limit": 0, "unit": "years"}, 84),
            ({"limit": 0, "unit": "months"}, 84),
            ({"limit": -5, "unit": "years"}, 84),
        ]
    )
    def test_parse(self, feature: dict | None, expected: int) -> None:
        assert parse_events_feature_to_months(cast(ProductFeature | None, feature)) == expected


class TestReconcileOrganizationEventsRetention(BaseTest):
    def _set_retention_feature(self, limit: int, unit: str) -> None:
        Organization.objects.filter(pk=self.organization.pk).update(
            available_product_features=[{"key": "product_analytics_data_retention", "limit": limit, "unit": unit}]
        )
        self.organization.refresh_from_db()

    def test_updates_all_mismatched_teams(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        previous_updated_at = timezone.now() - timedelta(days=1)
        Team.objects.filter(pk__in=[self.team.pk, other_team.pk]).update(
            event_retention_months=84, updated_at=previous_updated_at
        )
        self._set_retention_feature(1, "year")

        assert reconcile_organization_events_retention(self.organization) == 2

        self.team.refresh_from_db()
        other_team.refresh_from_db()
        assert self.team.event_retention_months == 12
        assert other_team.event_retention_months == 12
        assert self.team.updated_at > previous_updated_at
        assert other_team.updated_at > previous_updated_at

    def test_no_write_when_already_aligned(self) -> None:
        self._set_retention_feature(7, "years")
        Team.objects.filter(pk=self.team.pk).update(event_retention_months=84)

        assert reconcile_organization_events_retention(self.organization) == 0

    def test_reconciles_from_persisted_entitlement_not_snapshot(self) -> None:
        Team.objects.filter(pk=self.team.pk).update(event_retention_months=84)
        stale_org = Organization.objects.get(pk=self.organization.pk)
        self._set_retention_feature(1, "year")

        assert reconcile_organization_events_retention(stale_org) == 1

        self.team.refresh_from_db()
        assert self.team.event_retention_months == 12


@override_settings(EVENTS_DATA_RETENTION_ENFORCED=True)
class TestEventsRetentionMonthsForTeam(BaseTest):
    @parameterized.expand(
        [
            ("plan_period_only", 24, None, 24),
            ("shorter_set_period", 24, 12, 12),
            ("set_period_longer_than_a_downgraded_plan", 24, 36, 24),
            ("set_period_on_a_plan_past_the_standard_default", 84, 36, 36),
        ]
    )
    def test_takes_the_shorter_of_the_plan_and_the_set_window(
        self, _name: str, plan_months: int, set_months: int | None, expected: int
    ) -> None:
        self.team.event_retention_months = plan_months
        self.team.save()
        if set_months is not None:
            TeamEventsRetentionConfig.objects.create(team=self.team, events_retention_months=set_months)

        with self.assertNumQueries(1):
            assert events_retention_months_for_team(self.team, self.team.id) == expected
        with self.assertNumQueries(0):
            assert events_retention_months_for_team(self.team, self.team.id) == expected
