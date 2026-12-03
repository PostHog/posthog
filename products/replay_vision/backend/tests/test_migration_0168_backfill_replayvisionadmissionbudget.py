import datetime as dt
from importlib import import_module
from types import SimpleNamespace
from typing import Any

from posthog.test.base import TestMigrations

from django.db import connection

from posthog.models.team import Team

from products.replay_vision.backend.models.replay_vision_admission_budget import ReplayVisionAdmissionBudget

_CACHE = {
    "period_start": "admission_budget_period_start",
    "credits_used": "admission_budget_used",
    "credits_since_refresh": "admission_credits_since_refresh",
    "refreshed_at": "admission_budget_refreshed_at",
}

_SEQUENCE_VALUE = (
    "SELECT last_value FROM pg_sequences WHERE sequencename = 'replay_vision_replayvisionadmissionbudget_id_seq'"
)


class TestBackfillReplayVisionAdmissionBudget(TestMigrations):
    app = "replay_vision"
    migrate_from = "0167_backfill_replayscanner_version_changed_at"
    migrate_to = "0168_backfill_replayvisionadmissionbudget"

    def setUpBeforeMigration(self, apps: Any) -> None:
        ReplayScanner = apps.get_model("replay_vision", "ReplayScanner")
        Budget = apps.get_model("replay_vision", "ReplayVisionAdmissionBudget")
        self.child = Team.objects.create(
            organization=self.organization, project=self.team.project, parent_team=self.team
        )
        period = dt.datetime(2026, 11, 1, tzinfo=dt.UTC)
        refreshed = {
            "admission_budget_period_start": period,
            "admission_budget_used": 40,
            "admission_credits_since_refresh": 3,
            "admission_budget_refreshed_at": period + dt.timedelta(days=5),
        }
        defaults = {"model": "gemini-3.8-flash", "scanner_config": {"prompt": "p"}, "credit_limit": 500}
        self.without_a_row = ReplayScanner.objects.create(
            team_id=self.team.id, name="never copied", **refreshed, **defaults
        ).id
        self.never_refreshed = ReplayScanner.objects.create(team_id=self.team.id, name="cold", **defaults).id
        self.in_a_child_environment = ReplayScanner.objects.create(
            team_id=self.child.id, name="child", **refreshed, **defaults
        ).id
        self.with_a_stale_row = ReplayScanner.objects.create(
            team_id=self.team.id, name="stale", **refreshed, **defaults
        ).id
        Budget.objects.create(
            scanner_id=self.with_a_stale_row,
            organization_id=self.organization.id,
            credit_limit=100,
            period_start=period - dt.timedelta(days=30),
            credits_used=7,
            credits_since_refresh=0,
            refreshed_at=period - dt.timedelta(days=25),
        )

    def _rows(self) -> dict[Any, dict[str, Any]]:
        with connection.cursor() as cursor:
            cursor.execute("SELECT scanner_id, id, xmin::text FROM replay_vision_replayvisionadmissionbudget")
            versions = {scanner_id: (pk, xmin) for scanner_id, pk, xmin in cursor.fetchall()}
        return {
            row.scanner_id: {
                "version": versions[row.scanner_id],
                "organization_id": row.organization_id,
                "credit_limit": row.credit_limit,
                **{column: getattr(row, column) for column in _CACHE},
            }
            for row in ReplayVisionAdmissionBudget.objects.filter(organization_id=self.organization.id)
        }

    def test_every_refreshed_scanner_gets_a_row_matching_its_own_columns(self) -> None:
        ReplayScanner = self.apps.get_model("replay_vision", "ReplayScanner")  # type: ignore[union-attr]
        rows = self._rows()

        assert set(rows) == {self.without_a_row, self.in_a_child_environment, self.with_a_stale_row}
        for scanner_id, row in rows.items():
            scanner = ReplayScanner.objects.get(pk=scanner_id)
            assert {column: row[column] for column in _CACHE} == {
                column: getattr(scanner, source) for column, source in _CACHE.items()
            }
            assert row["credit_limit"] == scanner.credit_limit
            assert row["organization_id"] == Team.objects.get(pk=scanner.team_id).organization_id

    def test_running_it_again_writes_nothing(self) -> None:
        backfill = import_module(
            "products.replay_vision.backend.migrations.0168_backfill_replayvisionadmissionbudget"
        ).backfill_admission_budget
        before = self._rows()
        with connection.cursor() as cursor:
            cursor.execute(_SEQUENCE_VALUE)
            sequence_before = cursor.fetchone()

            backfill(self.apps, SimpleNamespace(connection=connection))

            cursor.execute(_SEQUENCE_VALUE)
            sequence_after = cursor.fetchone()

        # The row versions show that an already-correct row was not rewritten, and the sequence that no insert was attempted.
        assert self._rows() == before
        assert sequence_after == sequence_before
