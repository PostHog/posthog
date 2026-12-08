from pathlib import Path
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.models.team.team import Team

from products.signals.backend.models import SignalScoutConfig
from products.signals.backend.scout_harness.fleet_sweep import (
    MAX_PROJECTS_PER_RUN_CEILING,
    parse_fleet_sweep_settings,
    run_fleet_sweep,
)
from products.signals.backend.scout_harness.fleet_sync import fleet_fingerprint, fleet_stamps, materialize_scout_fleet
from products.signals.backend.scout_harness.lazy_seed import (
    CanonicalSkill,
    SyncResult,
    canonical_fleet_digest,
    canonical_skill_names,
    reset_canonical_caches,
)
from products.signals.backend.scout_harness.skill_loader import SIGNALS_SCOUT_SKILL_PREFIX
from products.skills.backend.models.skills import LLMSkill

PAYLOAD_PATH = "products.signals.backend.scout_harness.team_limits.posthoganalytics.get_feature_flag_payload"
CAPTURE_PATH = "products.signals.backend.scout_harness.fleet_sync.posthoganalytics.capture"
WITHHELD = "signals-scout-apm"


def _payload(**default_team_config: Any) -> dict:
    return {
        "guaranteed_team_ids": ["*"],
        "fleet_sweep": {"enabled": True},
        "default_team_config": default_team_config,
    }


def _synced_events(capture: Any) -> list[dict]:
    return [
        c.kwargs["properties"] for c in capture.call_args_list if c.kwargs.get("event") == "signals_scout_fleet_synced"
    ]


class TestScoutFleetSweep(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-general", enabled=True)

    def _other_wildcard_team(self) -> Team:
        team = Team.objects.create(organization=self.organization, name="other")
        SignalScoutConfig.objects.create(team=team, skill_name="signals-scout-general", enabled=True)
        return team

    def test_sweep_releases_a_withheld_scout_without_a_visit_then_does_nothing(self) -> None:
        disabled = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-logs", enabled=False)

        with patch(PAYLOAD_PATH, return_value=_payload(withheld_skills=[WITHHELD])):
            first = run_fleet_sweep()
        assert first.status == "complete"
        assert first.synced == 1
        assert LLMSkill.objects.filter(team=self.team, name="signals-scout-error-tracking", deleted=False).exists()
        assert not SignalScoutConfig.objects.filter(team=self.team, skill_name=WITHHELD).exists()

        with patch(PAYLOAD_PATH, return_value=_payload(withheld_skills=[WITHHELD])), patch(CAPTURE_PATH) as capture:
            unchanged = run_fleet_sweep()
        assert unchanged.status == "up_to_date"
        assert _synced_events(capture) == []

        released = _payload(withheld_skills=[WITHHELD], withheld_release_rollout={WITHHELD: 100})
        with patch(PAYLOAD_PATH, return_value=released), patch(CAPTURE_PATH) as capture:
            after_release = run_fleet_sweep()
        assert after_release.status == "complete"
        assert SignalScoutConfig.objects.filter(team=self.team, skill_name=WITHHELD).exists()
        assert [event["surface"] for event in _synced_events(capture)] == ["sweep"]
        disabled.refresh_from_db()
        assert disabled.enabled is False

    def test_sweep_skips_a_project_a_person_already_synced(self) -> None:
        with patch(PAYLOAD_PATH, return_value=_payload()):
            materialize_scout_fleet(self.team, surface="roster")
            with patch(CAPTURE_PATH) as capture:
                outcome = run_fleet_sweep()

        assert outcome.status == "complete"
        assert outcome.synced == 0
        assert _synced_events(capture) == []

    def test_sweep_reaches_a_project_once_it_leaves_skip_team_ids(self) -> None:
        skipped = self._other_wildcard_team()
        with patch(PAYLOAD_PATH, return_value={**_payload(), "skip_team_ids": [skipped.id]}):
            assert run_fleet_sweep().status == "complete"
        assert list(fleet_stamps([self.team.id, skipped.id])) == [self.team.id]

        with patch(PAYLOAD_PATH, return_value=_payload()):
            outcome = run_fleet_sweep()

        assert (outcome.status, outcome.synced) == ("complete", 1)
        assert set(fleet_stamps([self.team.id, skipped.id])) == {self.team.id, skipped.id}

    def test_sweep_syncs_against_the_payload_it_fingerprinted(self) -> None:
        reads = iter([_payload(withheld_skills=[WITHHELD])])
        with patch(PAYLOAD_PATH, side_effect=lambda *args, **kwargs: next(reads, None)):
            outcome = run_fleet_sweep()

        assert outcome.status == "complete"
        assert not SignalScoutConfig.objects.filter(team=self.team, skill_name=WITHHELD).exists()

    def test_sweep_refuses_to_start_when_the_canonical_fleet_shrank(self) -> None:
        with patch(PAYLOAD_PATH, return_value=_payload()):
            assert run_fleet_sweep().status == "complete"
        scouts = sorted(name for name in canonical_skill_names() if name.startswith(SIGNALS_SCOUT_SKILL_PREFIX))
        stamp_before = fleet_stamps([self.team.id])

        with (
            patch(PAYLOAD_PATH, return_value=_payload()),
            patch("products.signals.backend.scout_harness.fleet_sync.canonical_fleet_digest", return_value="partial"),
            patch(
                "products.signals.backend.scout_harness.fleet_sweep.canonical_skill_names",
                return_value=frozenset(scouts[:2]),
            ),
            patch("products.signals.backend.scout_harness.fleet_sweep.capture_exception") as capture_exception,
        ):
            first = run_fleet_sweep()
            second = run_fleet_sweep()

        assert (first.status, first.synced) == ("halted", 0)
        assert second.status == "halted"
        assert fleet_stamps([self.team.id]) == stamp_before
        assert capture_exception.call_count == 1

    def test_sweep_stops_at_the_first_project_whose_sync_trips_the_mass_prune_wire(self) -> None:
        other = self._other_wildcard_team()
        scouts = [name for name in canonical_skill_names() if name.startswith(SIGNALS_SCOUT_SKILL_PREFIX)]

        with (
            patch(PAYLOAD_PATH, return_value=_payload()),
            patch(
                "products.signals.backend.scout_harness.fleet_sync.sync_canonical_skills",
                return_value=SyncResult(pruned_skill_names=tuple(scouts)),
            ),
            patch("products.signals.backend.scout_harness.fleet_sync.capture_exception"),
            patch("products.signals.backend.scout_harness.fleet_sweep.capture_exception"),
        ):
            first = run_fleet_sweep()
            second = run_fleet_sweep()

        assert (first.status, first.synced) == ("halted", 1)
        assert second.status == "halted"
        assert list(fleet_stamps([self.team.id, other.id])) == [self.team.id]


class TestFleetFingerprint(SimpleTestCase):
    @parameterized.expand(
        [
            ("release percent", {"withheld_release_rollout": {WITHHELD: 50}}, True),
            (
                "release experiment",
                {"withheld_release_experiments": {WITHHELD: {"flag_key": "release", "enrollment_percent": 10}}},
                True,
            ),
            ("withheld list", {"withheld_skills": [WITHHELD, "signals-scout-logs"]}, True),
            ("tick cap", {"max_runs_per_tick": 3}, False),
        ]
    )
    def test_only_fleet_shaping_keys_change_the_fingerprint(self, _name: str, change: dict, changes: bool) -> None:
        now = timezone.now()
        base = _payload(withheld_skills=[WITHHELD])
        edited = _payload(**{"withheld_skills": [WITHHELD], **change})

        assert (fleet_fingerprint(base, now) != fleet_fingerprint(edited, now)) is changes

    def test_a_structured_output_schema_change_changes_the_fleet_digest(self) -> None:
        self.addCleanup(reset_canonical_caches)
        skill = CanonicalSkill(
            name="signals-scout-measure", description="d", body="b", allowed_tools=(), files=(), source_path=Path(".")
        )
        digests = []
        for schema in (None, {"type": "object"}):
            reset_canonical_caches()
            with patch(
                "products.signals.backend.scout_harness.lazy_seed.discover_canonical_skills",
                return_value=(CanonicalSkill(**{**skill.__dict__, "structured_output_schema": schema}),),
            ):
                digests.append(canonical_fleet_digest())

        assert digests[0] != digests[1]

    @parameterized.expand(
        [
            ("absent", None, False, None),
            ("enabled", {"enabled": True}, True, 50),
            ("oversized batch", {"enabled": True, "max_projects_per_run": 10**6}, True, MAX_PROJECTS_PER_RUN_CEILING),
        ]
    )
    def test_sweep_is_off_unless_enabled_and_batches_are_capped(
        self, _name: str, block: dict | None, enabled: bool, max_projects: int | None
    ) -> None:
        settings = parse_fleet_sweep_settings({"fleet_sweep": block} if block is not None else {})

        assert settings.enabled is enabled
        if max_projects is not None:
            assert settings.max_projects_per_run == max_projects
