import datetime as dt
from typing import Any

from posthog.test.base import TestMigrations

from posthog.models.team import Team

from products.replay_vision.backend.models.replay_scanner_sweep_state import SWEEP_STATE_FIELDS, ReplayScannerSweepState


class TestBackfillReplayScannerSweepState(TestMigrations):
    app = "replay_vision"
    migrate_from = "0160_replayscannersweepstate"
    migrate_to = "0161_backfill_replayscannersweepstate"

    def setUpBeforeMigration(self, apps: Any) -> None:
        ReplayScanner = apps.get_model("replay_vision", "ReplayScanner")
        SweepState = apps.get_model("replay_vision", "ReplayScannerSweepState")
        self.child = Team.objects.create(
            organization=self.organization, project=self.team.project, parent_team=self.team
        )
        self.swept_at = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)
        defaults = {"model": "gemini-3.8-flash", "scanner_config": {"prompt": "p"}}
        # The historical model has no copying save, so these are scanners from before the table existed.
        self.without_a_row = ReplayScanner.objects.create(
            team_id=self.team.id,
            name="never copied",
            last_swept_at=self.swept_at,
            last_seen_session_id="sess-tie",
            fast_read_bytes_by_hour={"2026-01-01T00": 5},
            sweep_throttle_factor=4,
            estimated_monthly_observations=77,
            filter_error="bad filter",
            **defaults,
        ).id
        self.in_a_child_environment = ReplayScanner.objects.create(team_id=self.child.id, name="child", **defaults).id
        self.with_a_stale_row = ReplayScanner.objects.create(
            team_id=self.team.id, name="stale", last_swept_at=self.swept_at, **defaults
        ).id
        SweepState.objects.create(
            scanner_id=self.with_a_stale_row, team_id=self.team.id, last_swept_at=self.swept_at - dt.timedelta(days=9)
        )

    def test_every_scanner_gets_a_row_matching_its_own_columns(self) -> None:
        ReplayScanner = self.apps.get_model("replay_vision", "ReplayScanner")  # type: ignore[union-attr]
        states = {state.pk: state for state in ReplayScannerSweepState.objects.for_team(self.team.id)}

        assert set(states) == {self.without_a_row, self.in_a_child_environment, self.with_a_stale_row}
        for scanner in ReplayScanner.objects.all():
            copied = {name: getattr(states[scanner.pk], name) for name in SWEEP_STATE_FIELDS}
            assert copied == {name: getattr(scanner, name) for name in SWEEP_STATE_FIELDS}
        # Stored under the project's main environment, where the copying save puts new rows.
        assert states[self.in_a_child_environment].team_id == self.team.id
