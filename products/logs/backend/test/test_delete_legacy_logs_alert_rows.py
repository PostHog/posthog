from io import StringIO
from uuid import UUID

from posthog.test.base import APIBaseTest

from django.core.management import call_command

from posthog.models import Organization, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.scoping import team_scope

from products.alerts_platform.backend.facade import testing as platform_testing
from products.alerts_platform.backend.facade.api import upsert_configuration
from products.alerts_platform.backend.facade.contracts import PlatformConfigurationSnapshot
from products.alerts_platform.backend.facade.enums import PlatformAlertOwner
from products.cdp.backend.facade.models import HogFunction
from products.logs.backend.models import LogsAlertConfiguration, LogsAlertEvent
from products.logs.backend.platform_alert_backfill import platform_upsert_of
from products.logs.backend.platform_hooks import logs_alert_creator, logs_alert_viewer


class TestDeleteLegacyLogsAlertRows(APIBaseTest):
    def _alert(self, *, row_owner: PlatformAlertOwner, copy_owner: PlatformAlertOwner | None) -> LogsAlertConfiguration:
        alert = LogsAlertConfiguration.objects.create(
            team=self.team,
            name="API errors",
            filters={"serviceNames": ["api"]},
            owner=row_owner,
            created_by=self.user,
        )
        for kind in (LogsAlertEvent.Kind.CHECK, LogsAlertEvent.Kind.SNOOZE):
            LogsAlertEvent.objects.create(
                alert=alert, kind=kind, threshold_breached=False, state_before="ok", state_after="ok"
            )
        if copy_owner is not None:
            with team_scope(self.team.id):
                upsert_configuration(platform_upsert_of(alert))
                platform_testing.set_owner(platform_testing.copy_of(alert.id).id, copy_owner)
        return alert

    def _copies(self, alerts: list[LogsAlertConfiguration]) -> dict[UUID, PlatformConfigurationSnapshot]:
        with team_scope(self.team.id):
            return {alert.id: platform_testing.copy_of(alert.id) for alert in alerts}

    def _run(self, *options: str) -> list[str]:
        out = StringIO()
        call_command(
            "delete_legacy_alert_rows", "--source", "logs", "--team-id", str(self.team.id), *options, stdout=out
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
        copies_before = self._copies(moved)
        destination = HogFunction.objects.create(
            team=self.team,
            name="alert destination",
            type="destination",
            hog="return event",
            filters={
                "events": [{"id": "$logs_alert_firing", "type": "events"}],
                "properties": [{"key": "alert_id", "value": str(moved[0].id), "operator": "exact", "type": "event"}],
            },
        )
        activity_before = ActivityLog.objects.filter(team_id=self.team.id).count()

        assert self._run() == [
            f"Team {self.team.id}: 4 platform-owned alerts, 3 rows to delete",
            "logs: 1 teams, 4 platform-owned alerts, 3 rows to delete (dry run)",
        ]
        assert LogsAlertConfiguration.objects.filter(team_id=self.team.id).count() == 6

        assert self._run("--apply", "--batch-size", "2")[-1] == "logs: 1 teams, 4 platform-owned alerts, 3 rows deleted"
        assert set(LogsAlertConfiguration.objects.filter(team_id=self.team.id).values_list("id", flat=True)) == {
            alert.id for alert in kept
        }
        assert set(LogsAlertEvent.objects.values_list("alert_id", flat=True)) == {alert.id for alert in kept}
        assert self._copies(moved) == copies_before
        destination.refresh_from_db()
        assert not destination.deleted
        assert ActivityLog.objects.filter(team_id=self.team.id).count() == activity_before
        # A refused delivery still reaches the creator through the copy.
        assert logs_alert_creator(team_id=self.team.id, alert_id=moved[0].id) == self.user.id
        assert logs_alert_viewer(team_id=self.team.id, alert_id=moved[0].id, user_id=self.user.id)
        outsider = User.objects.create_and_join(Organization.objects.create(name="Other"), "outsider@example.com", None)
        assert not logs_alert_viewer(team_id=self.team.id, alert_id=moved[0].id, user_id=outsider.id)

        assert self._run("--apply")[-1] == "logs: 1 teams, 4 platform-owned alerts, 0 rows deleted"
