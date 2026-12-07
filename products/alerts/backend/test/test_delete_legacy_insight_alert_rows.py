from io import StringIO
from uuid import UUID

from posthog.test.base import APIBaseTest

from django.core.management import call_command

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.scoping import team_scope

from products.alerts.backend.models.alert import (
    AlertCheck,
    AlertConfiguration,
    AlertSubscription,
    InvestigationStatus,
    Threshold,
)
from products.alerts.backend.models.investigation import InsightAlertInvestigation
from products.alerts.backend.platform_source_cycle import platform_upsert_of
from products.alerts.backend.test.insight_alerts import create_insight_alert
from products.alerts_platform.backend.facade import testing as platform_testing
from products.alerts_platform.backend.facade.api import upsert_configuration
from products.alerts_platform.backend.facade.contracts import PlatformConfigurationSnapshot
from products.alerts_platform.backend.facade.enums import PlatformAlertOwner
from products.cdp.backend.facade.models import HogFunction


class TestDeleteLegacyInsightAlertRows(APIBaseTest):
    def _alert(self, *, row_owner: PlatformAlertOwner, copy_owner: PlatformAlertOwner | None) -> AlertConfiguration:
        alert = create_insight_alert(self.team, owner=row_owner)
        AlertCheck.objects.create(alert_configuration=alert)
        AlertSubscription.objects.create(alert_configuration=alert, user=self.user)
        if copy_owner is not None:
            upsert = platform_upsert_of(alert)
            assert upsert is not None
            with team_scope(self.team.id):
                upsert_configuration(upsert)
                platform_testing.set_owner(platform_testing.copy_of(alert.id).id, copy_owner)
        return alert

    def _copies(self, alerts: list[AlertConfiguration]) -> dict[UUID, PlatformConfigurationSnapshot]:
        with team_scope(self.team.id):
            return {alert.id: platform_testing.copy_of(alert.id) for alert in alerts}

    def _run(self, *options: str) -> list[str]:
        out = StringIO()
        call_command(
            "delete_legacy_alert_rows", "--source", "insight", "--team-id", str(self.team.id), *options, stdout=out
        )
        return out.getvalue().splitlines()

    def test_deletes_only_the_rows_of_alerts_the_platform_owns_and_leaves_their_copies(self) -> None:
        moved = [
            self._alert(row_owner=PlatformAlertOwner.PLATFORM, copy_owner=PlatformAlertOwner.PLATFORM) for _ in range(3)
        ]
        kept = [
            self._alert(row_owner=PlatformAlertOwner.SOURCE, copy_owner=PlatformAlertOwner.SOURCE),
            self._alert(row_owner=PlatformAlertOwner.SOURCE, copy_owner=None),
            self._alert(row_owner=PlatformAlertOwner.SOURCE, copy_owner=PlatformAlertOwner.PLATFORM),
        ]
        orphan = Threshold.objects.create(team=self.team, insight=kept[0].insight, configuration={})
        copies_before = self._copies(moved)
        investigation = InsightAlertInvestigation.objects.unscoped().create(
            team=self.team,
            alert_configuration=moved[0],
            configuration_id=copies_before[moved[0].id].id,
            evaluation_key="evaluation",
            kind=InsightAlertInvestigation.Kind.AGENT,
            status=InvestigationStatus.DONE,
        )
        destination = HogFunction.objects.create(
            team=self.team,
            name="alert destination",
            type="destination",
            hog="return event",
            filters={
                "events": [{"id": "$insight_alert_firing", "type": "events"}],
                "properties": [{"key": "alert_id", "value": str(moved[0].id), "operator": "exact", "type": "event"}],
            },
        )
        activity_before = ActivityLog.objects.filter(team_id=self.team.id).count()

        assert self._run()[-3:] == [
            "insight: 1 teams, 4 platform-owned alerts, 3 rows to delete (dry run)",
            f"Team {self.team.id}: 1 unused thresholds to delete",
            "insight: 1 unused thresholds to delete (dry run)",
        ]
        assert AlertConfiguration.objects.filter(team_id=self.team.id).count() == 6
        assert Threshold.objects.filter(id=orphan.id).exists()

        assert self._run("--apply", "--batch-size", "2")[-3:] == [
            "insight: 1 teams, 4 platform-owned alerts, 3 rows deleted",
            f"Team {self.team.id}: 1 unused thresholds deleted",
            "insight: 1 unused thresholds deleted",
        ]
        moved_ids = {alert.id for alert in moved}
        assert set(AlertConfiguration.objects.filter(team_id=self.team.id).values_list("id", flat=True)) == {
            alert.id for alert in kept
        }
        assert set(Threshold.objects.filter(team_id=self.team.id).values_list("id", flat=True)) == {
            alert.threshold_id for alert in kept
        }
        assert not AlertCheck.objects.filter(alert_configuration_id__in=moved_ids).exists()
        assert not AlertSubscription.objects.filter(alert_configuration_id__in=moved_ids).exists()
        assert AlertCheck.objects.filter(alert_configuration__in=kept).count() == 3
        investigation.refresh_from_db()
        assert investigation.alert_configuration_id is None
        assert self._copies(moved) == copies_before
        destination.refresh_from_db()
        assert not destination.deleted
        assert ActivityLog.objects.filter(team_id=self.team.id).count() == activity_before

        assert self._run("--apply")[-2:] == [
            "insight: 1 teams, 4 platform-owned alerts, 0 rows deleted",
            "insight: 0 unused thresholds deleted",
        ]

    def test_a_team_run_leaves_other_teams_unused_thresholds(self) -> None:
        other_team = self.create_team_with_organization(organization=self.organization)
        other_alert = create_insight_alert(other_team)
        other_orphan = Threshold.objects.create(team=other_team, insight=other_alert.insight, configuration={})
        own_alert = create_insight_alert(self.team)
        own_orphan = Threshold.objects.create(team=self.team, insight=own_alert.insight, configuration={})

        self._run("--apply")

        assert not Threshold.objects.filter(id=own_orphan.id).exists()
        assert Threshold.objects.filter(id=other_orphan.id).exists()
