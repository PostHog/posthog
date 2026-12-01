from datetime import UTC, datetime
from typing import Any

from posthog.test.base import TestMigrations

from posthog.models.team.team import Team

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
SWITCH_FIELDS = (
    "realtime_enabled_at",
    "last_backfill_events_at",
    "last_backfill_person_properties_at",
    "last_realtime_cohort_calculation_at",
)


class TestTurnOffRealtimeForDailyCohorts(TestMigrations):
    app = "cohorts"
    migrate_from = "0024_backfill_cohort_condition_type"
    migrate_to = "0025_turn_off_realtime_for_daily_cohorts"

    def setUpBeforeMigration(self, apps: Any) -> None:
        Cohort = apps.get_model("cohorts", "Cohort")
        other_team = Team.objects.create(organization=self.organization)

        def cohort(cohort_type: str | None, team: Team = self.team, on: bool = True, **fields: Any) -> int:
            switch = dict.fromkeys(SWITCH_FIELDS, STAMP) if on else {}
            return Cohort.objects.create(team_id=team.id, cohort_type=cohort_type, **switch, **fields).id

        self.turned_off = {
            cohort(None),
            cohort(None, team=other_team),
            cohort(None, is_static=True),
            cohort(None, deleted=True),
        }
        self.left_alone = {cohort("realtime"), cohort("behavioral")}
        self.already_off = cohort(None, on=False, last_backfill_events_at=STAMP)

    def test_clears_the_switch_only_on_cohorts_without_a_type(self) -> None:
        Cohort = self.apps.get_model("cohorts", "Cohort")  # type: ignore[union-attr]
        rows = {
            row["id"]: tuple(row[field] for field in SWITCH_FIELDS)
            for row in Cohort.objects.filter(id__in=self.turned_off | self.left_alone | {self.already_off}).values(
                "id", *SWITCH_FIELDS
            )
        }

        assert {cohort_id: rows[cohort_id] for cohort_id in self.turned_off} == dict.fromkeys(
            self.turned_off, (None, None, None, None)
        )
        assert {cohort_id: rows[cohort_id] for cohort_id in self.left_alone} == dict.fromkeys(
            self.left_alone, (STAMP,) * 4
        )
        assert rows[self.already_off] == (None, STAMP, None, None)
