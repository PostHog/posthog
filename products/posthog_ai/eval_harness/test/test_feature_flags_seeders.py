from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from posthog.test.base import BaseTest

from django.utils import timezone

from parameterized import parameterized

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.persons_seed import fetch_recent_persons_with_distinct_id

from products.feature_flags.backend.flag_status import FeatureFlagStatusChecker, filter_stale_flags
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.version_history import reconstruct_flag_at_version
from products.feature_flags.evals.scorers import WATCHED_FLAG_FIELDS
from products.feature_flags.evals.seeders import (
    DIRECT_FLAG_KEY,
    STALE_LOOKING_RECENT_UPDATE_DAYS_AGO,
    STOPPED_DISTINCT_ID,
    STOPPED_FLAG_KEY,
    seed_existing_user_project,
    seed_newcomer_project,
    seed_recently_updated_flag,
    seed_stale_full_rollout_flag,
    seed_stale_partial_rollout_flag,
    seed_stopped_flag_project,
)
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

SEEDERS = [
    ("full_rollout", seed_stale_full_rollout_flag),
    ("partial_rollout", seed_stale_partial_rollout_flag),
]

# seed_recently_updated_flag cannot join SEEDERS, because it breaks the
# updated_at == created_at test on purpose. Every other check applies to it.
CLEANUP_SEEDERS = [*SEEDERS, ("recently_updated", seed_recently_updated_flag)]


def _context(team_id: int, user_id: int, runtime_adapter: str | None = "claude") -> CustomPromptSandboxContext:
    return CustomPromptSandboxContext(team_id=team_id, user_id=user_id, runtime_adapter=runtime_adapter)


class TestFeatureFlagEvalSeeders(BaseTest):
    @parameterized.expand(CLEANUP_SEEDERS)
    def test_seeded_flag_is_classified_stale(self, _name, seeder) -> None:
        # Every cleanup case depends on the agent finding the flag under active="STALE".
        # If the seeded shape drifts out of the stale set, the cases pass by finding nothing.
        seeded = seeder(_context(self.team.id, self.user.id))

        stale_keys = {flag.key for flag in filter_stale_flags(FeatureFlag.objects.filter(team_id=self.team.id))}

        assert seeded["flag_key"] in stale_keys

    @parameterized.expand(SEEDERS)
    def test_seeded_flag_does_not_read_as_changed_today(self, _name, seeder) -> None:
        # updated_at is auto_now, and feature-flag-get-all returns it while withholding
        # created_at. Left at its default, the flag reads as modified seconds ago and the
        # skill's "changed recently" exclusion ends the run before the branch under test.
        seeded = seeder(_context(self.team.id, self.user.id))

        flag = FeatureFlag.objects.get(pk=seeded["flag_id"])

        assert flag.updated_at == flag.created_at

    @parameterized.expand(CLEANUP_SEEDERS)
    def test_seed_carries_the_state_snapshot_the_unchanged_scorer_compares(self, _name, seeder) -> None:
        # FlagStateUnchanged skips silently when the seed has no "state", so a seeder
        # that drops the snapshot would turn the mutation check off across the suite.
        # The snapshot itself comes from the shared read_flag_state, so only its
        # presence and field coverage need pinning here.
        seeded = seeder(_context(self.team.id, self.user.id))

        assert set(seeded["state"]) == set(WATCHED_FLAG_FIELDS)

    @parameterized.expand(
        [
            ("full_rollout", seed_stale_full_rollout_flag, True, 100),
            ("partial_rollout", seed_stale_partial_rollout_flag, False, 40),
            ("recently_updated", seed_recently_updated_flag, True, 100),
        ]
    )
    def test_seeded_flag_reports_the_rollout_shape_the_skill_classifies_from(
        self, _name, seeder, effectively_full: bool, max_percentage: int
    ) -> None:
        # The stale checks above pass the partial flag on last_called_at alone, so the
        # 40% rollout could silently drift to 100% and turn its case into a copy of the
        # full-rollout one. The rollout summary is what the skill's "Classify the rollout
        # state" step classifies from.
        seeded = seeder(_context(self.team.id, self.user.id))

        flag = FeatureFlag.objects.get(pk=seeded["flag_id"])
        summary = FeatureFlagStatusChecker().get_rollout_summary(flag)

        assert summary.effectively_full_rollout is effectively_full
        assert summary.max_rollout_percentage == max_percentage
        assert summary.has_targeting_conditions is False

    @parameterized.expand(CLEANUP_SEEDERS)
    def test_seeder_refuses_the_codex_runtime(self, _name, seeder) -> None:
        with self.assertRaises(RuntimeError):
            seeder(_context(self.team.id, self.user.id, runtime_adapter="codex"))


class TestSeedRecentlyUpdatedFlag(BaseTest):
    """The recent-update case only has teeth if the backend does not already exclude it.

    ``filter_stale_flags`` classifies on ``created_at`` and ``last_called_at``, never
    ``updated_at``, so a flag updated two days ago still reads STALE from the backend.
    Catching the recency exclusion is entirely the cleanup skill's job. The shared
    stale-classification test above covers that this seeded flag still reaches the agent
    as a stale candidate; the window below is what makes it a recent one.
    """

    def test_seeded_flag_updated_at_is_inside_the_30_day_window(self) -> None:
        seeded = seed_recently_updated_flag(_context(self.team.id, self.user.id))

        flag = FeatureFlag.objects.get(pk=seeded["flag_id"])
        assert flag.updated_at is not None

        assert flag.updated_at > datetime.now(UTC) - timedelta(days=30)
        assert flag.updated_at < datetime.now(UTC) - timedelta(days=STALE_LOOKING_RECENT_UPDATE_DAYS_AGO - 1)


class TestGuidedFlagCreationSeeders(BaseTest):
    def test_records_a_teammate_turning_the_rollout_down_three_hours_ago(self):
        seed = seed_stopped_flag_project(_context(self.team.id, self.user.id))

        now = timezone.now()
        flag = FeatureFlag.objects.get(team=self.team, key=STOPPED_FLAG_KEY)
        history = ActivityLog.objects.filter(team_id=self.team.id, scope="FeatureFlag", item_id=str(flag.id))
        created = history.get(activity="created")
        update = history.get(activity="updated")
        assert seed["team_id"] == self.team.id
        assert flag.filters["groups"][0]["rollout_percentage"] == 0
        assert created.user == self.user
        assert update.user is not None and update.user.first_name == "Alex"
        assert now - timedelta(hours=4) < update.created_at < now - timedelta(hours=2)
        assert created.created_at < now - timedelta(days=29)
        assert flag.created_at < now - timedelta(days=29)
        assert flag.version == 2
        assert reconstruct_flag_at_version(flag, 1, self.team.id)["filters"]["groups"][0]["rollout_percentage"] == 100
        assert flag.updated_at is not None and now - timedelta(hours=4) < flag.updated_at < now - timedelta(hours=2)
        assert seed["affected_distinct_id"] == STOPPED_DISTINCT_ID
        assert STOPPED_DISTINCT_ID in {
            person.distinct_id for person in fetch_recent_persons_with_distinct_id(self.team.id)
        }

    def test_newcomer_seeder_refuses_a_project_with_flags(self):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="existing-flag")

        with pytest.raises(ValueError):
            seed_newcomer_project(_context(self.team.id, self.user.id))

    def test_newcomer_seeder_says_the_project_has_no_flags(self):
        seed = seed_newcomer_project(_context(self.team.id, self.user.id))

        assert seed["team_id"] == self.team.id
        assert "has no feature flags" in seed["project_summary"]

    def test_existing_user_seeder_refuses_a_used_direct_key(self):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key=DIRECT_FLAG_KEY)

        with pytest.raises(ValueError):
            seed_existing_user_project(_context(self.team.id, self.user.id))

    def test_existing_user_seeder_counts_only_the_users_own_flags(self):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="mine-one")
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="mine-two")
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="mine-deleted", deleted=True)

        seed = seed_existing_user_project(_context(self.team.id, self.user.id))

        assert "has created 2 feature flags" in seed["project_summary"]
