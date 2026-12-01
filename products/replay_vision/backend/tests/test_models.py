from datetime import timedelta

from posthog.test.base import APIBaseTest, BaseTest

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from parameterized import parameterized

from posthog.models.team import Team

from products.replay_vision.backend.models import ReplayObservation, ReplayScanner
from products.replay_vision.backend.models.replay_observation import ObservationStatus, ObservationTrigger
from products.replay_vision.backend.models.replay_scanner import ScannerModel, ScannerProvider, ScannerType
from products.replay_vision.backend.models.replay_scanner_sweep_state import SWEEP_STATE_FIELDS, ReplayScannerSweepState
from products.replay_vision.backend.queries.filter_errors import record_filter_error
from products.replay_vision.backend.sweep_state_parity import sweep_state_drift
from products.replay_vision.backend.tests.helpers import (
    make_observation,
    make_scanner,
    snapshot_for as _snapshot_for,
)


class TestReplayScanner(BaseTest):
    def _create_scanner(self, **overrides) -> ReplayScanner:
        return make_scanner(self.team, **overrides)

    def test_create_with_required_fields(self) -> None:
        scanner = self._create_scanner()
        self.assertEqual(scanner.scanner_type, ScannerType.MONITOR)
        self.assertTrue(scanner.enabled)
        self.assertEqual(scanner.provider, ScannerProvider.GOOGLE)
        self.assertEqual(scanner.sampling_rate, 1.0)
        self.assertEqual(scanner.scanner_version, 1)
        self.assertFalse(scanner.emits_signals)
        self.assertIsNotNone(scanner.last_swept_at)

    def test_unique_team_name(self) -> None:
        self._create_scanner(name="dup")
        with self.assertRaises(IntegrityError):
            self._create_scanner(name="dup")

    def test_same_name_different_teams_allowed(self) -> None:
        other_team = self.organization.teams.create(name="other")
        self._create_scanner(name="shared")
        ReplayScanner.objects.create(
            team=other_team,
            name="shared",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "test"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )

    def test_str_includes_name_and_type(self) -> None:
        scanner = self._create_scanner(name="checkout-friction", scanner_type=ScannerType.CLASSIFIER)
        self.assertIn("checkout-friction", str(scanner))
        self.assertIn(ScannerType.CLASSIFIER.value, str(scanner))

    @parameterized.expand(
        [
            ("below_zero", -0.1, True),
            ("above_one", 1.5, True),
            ("zero_boundary", 0.0, False),
            ("one_boundary", 1.0, False),
        ]
    )
    def test_sampling_rate_constraint(self, label: str, value: float, expect_error: bool) -> None:
        if expect_error:
            with self.assertRaises(IntegrityError):
                self._create_scanner(name=label, sampling_rate=value)
        else:
            self._create_scanner(name=label, sampling_rate=value)

    def test_scanner_version_starts_at_one(self) -> None:
        scanner = self._create_scanner()
        self.assertEqual(scanner.scanner_version, 1)

    @parameterized.expand(
        [
            ("scanner_type", ScannerType.CLASSIFIER),
            ("scanner_config", {"prompt": "different prompt"}),
            ("query", {"properties": [{"key": "foo"}]}),
            ("sampling_rate", 0.25),
            ("model", ScannerModel.GEMINI_3_5_FLASH_LITE),
            ("emits_signals", True),
            ("scope", {"kind": "experiment", "experiment_id": 42, "variants": ["control", "test"]}),
        ]
    )
    def test_scanner_version_bumps_on_tracked_field_change(self, field: str, new_value) -> None:
        scanner = self._create_scanner()
        setattr(scanner, field, new_value)
        scanner.save()
        self.assertEqual(scanner.scanner_version, 2)

    @parameterized.expand(
        [
            ("scope_change_stales", {"prompt": "p", "experiment_id": 42, "variants": ["test"]}, True),
            ("prompt_only_change_keeps", {"prompt": "sharper", "experiment_id": 42}, False),
        ]
    )
    def test_experiment_config_edits_stale_the_estimate_only_on_scope_change(
        self, _label: str, new_config: dict, expect_stale: bool
    ) -> None:
        # The experiment type's volume is set by experiment_id/variants inside scanner_config, so
        # only a scope change may reset the estimate; a prompt edit must not discard it.
        scanner = self._create_scanner(
            scanner_type=ScannerType.EXPERIMENT,
            scanner_config={"prompt": "p", "experiment_id": 42},
        )
        stamped = timezone.now()
        ReplayScanner.objects.filter(pk=scanner.pk).update(estimated_monthly_observations=100, estimated_at=stamped)
        scanner.refresh_from_db()

        scanner.scanner_config = new_config
        scanner.save()
        scanner.refresh_from_db()

        self.assertEqual(scanner.scanner_version, 2)
        self.assertEqual(scanner.estimated_at is None, expect_stale)

    def test_scope_change_stales_the_estimate(self) -> None:
        scanner = self._create_scanner()
        ReplayScanner.objects.filter(pk=scanner.pk).update(
            estimated_monthly_observations=100, estimated_at=timezone.now()
        )
        scanner.refresh_from_db()

        scanner.scope = {"kind": "experiment", "experiment_id": 42, "variants": ["control", "test"]}
        scanner.save()
        scanner.refresh_from_db()

        self.assertIsNone(scanner.estimated_at)

    def test_scanner_version_does_not_bump_on_metadata_change(self) -> None:
        scanner = self._create_scanner(name="original")
        scanner.name = "renamed"
        scanner.description = "now described"
        scanner.save()
        self.assertEqual(scanner.scanner_version, 1)

    def test_scanner_version_does_not_bump_on_no_change(self) -> None:
        scanner = self._create_scanner()
        scanner.save()
        self.assertEqual(scanner.scanner_version, 1)

    def test_scanner_version_bumps_per_save_of_changed_config(self) -> None:
        scanner = self._create_scanner()
        scanner.sampling_rate = 0.5
        scanner.save()
        scanner.sampling_rate = 0.25
        scanner.save()
        self.assertEqual(scanner.scanner_version, 3)

    def test_scanner_version_does_not_bump_with_non_tracked_update_fields(self) -> None:
        scanner = self._create_scanner()
        scanner.scanner_config = {"prompt": "in-memory only"}  # tracked change in memory
        scanner.enabled = False
        scanner.save(update_fields=["enabled"])  # save only enabled — tracked change shouldn't bump
        scanner.refresh_from_db()
        self.assertEqual(scanner.scanner_version, 1)
        self.assertFalse(scanner.enabled)

    def test_scanner_version_bumps_with_tracked_update_field_persists(self) -> None:
        scanner = self._create_scanner()
        scanner.scanner_config = {"prompt": "persisted"}
        scanner.save(update_fields=["scanner_config"])
        scanner.refresh_from_db()
        self.assertEqual(scanner.scanner_version, 2)
        self.assertEqual(scanner.scanner_config, {"prompt": "persisted"})

    @parameterized.expand([("full_save", None), ("update_fields_save", ["enabled"])])
    def test_reenabling_resets_sweep_watermark(self, _label: str, update_fields: list[str] | None) -> None:
        # Without the reset, a re-enabled scanner backfills every session since it was disabled.
        stale = timezone.now() - timedelta(days=21)
        scanner = self._create_scanner(
            enabled=False,
            last_swept_at=stale,
            last_seen_session_id="sess-tie",
            deep_swept_through=stale,
        )
        scanner.enabled = True
        scanner.save(update_fields=update_fields)
        scanner.refresh_from_db()
        self.assertGreater(scanner.last_swept_at, timezone.now() - timedelta(hours=1))
        self.assertEqual(scanner.last_seen_session_id, "")
        # The deep pass sweeps from here to last_swept_at, so a stale value would cover the whole gap.
        self.assertEqual(scanner.deep_swept_through, scanner.last_swept_at)

    @parameterized.expand(
        [
            ("disable", True, False),
            ("stays_enabled", True, True),
            ("stays_disabled", False, False),
        ]
    )
    def test_watermark_is_kept_unless_reenabled(self, label: str, enabled_before: bool, enabled_after: bool) -> None:
        stale = timezone.now() - timedelta(days=21)
        scanner = self._create_scanner(
            name=label,
            enabled=enabled_before,
            last_swept_at=stale,
            last_seen_session_id="sess-tie",
            deep_swept_through=stale,
        )
        scanner.enabled = enabled_after
        scanner.description = "touched"
        scanner.save()
        scanner.refresh_from_db()
        self.assertEqual(scanner.last_swept_at, stale)
        self.assertEqual(scanner.last_seen_session_id, "sess-tie")
        self.assertEqual(scanner.deep_swept_through, stale)

    def test_full_save_does_not_clobber_sweep_owned_columns(self) -> None:
        # A concurrent sweep stamps these via targeted updates; a full save from a stale
        # in-memory instance (any API PATCH) must not write them back to their old values.
        scanner = self._create_scanner()
        watermark = timezone.now() - timedelta(days=3)
        stamp = timezone.now() - timedelta(days=10)
        ReplayScanner.objects.filter(pk=scanner.pk).update(
            last_swept_at=watermark,
            last_seen_session_id="sess-tie",
            limit_notified_period_start=stamp,
            primed_at=stamp,
            estimated_at=stamp,
            estimated_monthly_observations=1234,
        )
        scanner.name = "renamed during a sweep"
        scanner.save()
        scanner.refresh_from_db()
        self.assertEqual(scanner.name, "renamed during a sweep")
        self.assertEqual(scanner.last_swept_at, watermark)
        self.assertEqual(scanner.last_seen_session_id, "sess-tie")
        self.assertEqual(scanner.limit_notified_period_start, stamp)
        self.assertEqual(scanner.primed_at, stamp)
        self.assertEqual(scanner.estimated_at, stamp)
        self.assertEqual(scanner.estimated_monthly_observations, 1234)


def _conditional_update(scanner: ReplayScanner) -> None:
    stamp = timezone.now() - timedelta(hours=1)
    moved = ReplayScanner.objects.filter(pk=scanner.pk, last_swept_at=scanner.last_swept_at).update(
        last_swept_at=stamp, last_seen_session_id="sess-tie", primed_at=stamp, filter_error="bad filter"
    )
    assert moved == 1


def _bulk_update(scanner: ReplayScanner) -> None:
    scanner.fast_read_bytes_by_hour = {"2026-01-01T00": 5}
    scanner.sweep_throttle_factor = 4
    ReplayScanner.objects.bulk_update([scanner], ["fast_read_bytes_by_hour", "sweep_throttle_factor"])


def _targeted_save(scanner: ReplayScanner) -> None:
    scanner.estimated_monthly_observations = 77
    scanner.estimated_at = timezone.now()
    scanner.save(update_fields=["estimated_monthly_observations", "estimated_at"])


def _reenable(scanner: ReplayScanner) -> None:
    ReplayScanner.objects.filter(pk=scanner.pk).update(
        enabled=False, last_swept_at=timezone.now() - timedelta(days=9), last_seen_session_id="sess-old"
    )
    scanner.refresh_from_db()
    scanner.enabled = True
    scanner.save()


def _edit_the_filter(scanner: ReplayScanner) -> None:
    ReplayScanner.objects.filter(pk=scanner.pk).update(filter_error="bad filter", filter_error_at=timezone.now())
    scanner.refresh_from_db()
    scanner.sampling_rate = 0.5
    scanner.save()


class TestSweepStateMirror(BaseTest):
    def _state(self, scanner: ReplayScanner) -> ReplayScannerSweepState:
        return ReplayScannerSweepState.objects.for_team(self.team.id).get(pk=scanner.pk)

    @parameterized.expand(
        [
            ("created", lambda scanner: None),
            ("conditional_update", _conditional_update),
            ("bulk_update", _bulk_update),
            ("targeted_save", _targeted_save),
            ("reenabled", _reenable),
            ("filter_edited", _edit_the_filter),
            # Goes through `all_origins`, the manager the by-pk writers use.
            ("filter_error_recorded", lambda scanner: record_filter_error(scanner, "bad filter")),
        ]
    )
    def test_every_write_path_copies_the_sweep_state(self, _name: str, write) -> None:
        # Readers will switch to the sweep-state table, so a write path that skips it leaves them stale.
        scanner = make_scanner(self.team, sweep_paused_until=timezone.now() + timedelta(hours=1))

        write(scanner)

        scanner.refresh_from_db()
        state = self._state(scanner)
        assert {name: getattr(state, name) for name in SWEEP_STATE_FIELDS} == {
            name: getattr(scanner, name) for name in SWEEP_STATE_FIELDS
        }

    def test_a_conditional_update_that_matches_nothing_leaves_the_sweep_state_alone(self) -> None:
        scanner = make_scanner(self.team)
        stale_watermark = scanner.last_swept_at - timedelta(days=1)

        moved = ReplayScanner.objects.filter(pk=scanner.pk, last_swept_at=stale_watermark).update(
            last_swept_at=timezone.now()
        )

        assert moved == 0
        assert self._state(scanner).last_swept_at == scanner.last_swept_at

    def test_a_save_updates_the_sweep_state_row_already_loaded_on_the_scanner(self) -> None:
        # Readers go through `scanner.sweep_state`, so a row loaded before the save must not keep the old estimate.
        scanner = make_scanner(self.team)
        ReplayScanner.objects.filter(pk=scanner.pk).update(estimated_at=timezone.now())
        loaded = ReplayScanner.objects.select_related("sweep_state").get(pk=scanner.pk)
        assert loaded.sweep_state.estimated_at is not None

        loaded.sampling_rate = 0.5
        loaded.save()

        assert loaded.sweep_state.estimated_at is None

    @parameterized.expand([("loaded_without_the_join", False), ("loaded_with_the_join", True)])
    def test_a_full_save_restores_a_missing_sweep_state_row(self, _name: str, joined: bool) -> None:
        # A save racing a delete re-inserts the scanner after the cascade removed its row. The join caches the miss.
        scanner = make_scanner(self.team)
        ReplayScannerSweepState.objects.for_team(self.team.id).filter(pk=scanner.pk).delete()
        scanners = ReplayScanner.objects.select_related("sweep_state") if joined else ReplayScanner.objects
        loaded = scanners.get(pk=scanner.pk)

        loaded.save()

        assert self._state(scanner).last_swept_at == scanner.last_swept_at
        assert loaded.sweep_state.last_swept_at == scanner.last_swept_at

    def test_a_child_environments_sweep_state_is_found_through_its_own_team(self) -> None:
        # The row is stored under the project's main environment, so a lookup by the scanner's own team must resolve to it.
        child = Team.objects.create(organization=self.organization, project=self.team.project, parent_team=self.team)
        scanner = make_scanner(child)

        state = ReplayScannerSweepState.objects.for_team(child.id).get(pk=scanner.pk)

        assert state.team_id == self.team.id

    def test_the_parity_check_reports_missing_and_differing_rows(self) -> None:
        # The check decides when readers may switch tables, so it must not call a drifted table in sync.
        in_sync = make_scanner(self.team, name="in sync")
        missing = make_scanner(self.team, name="missing")
        differing = make_scanner(self.team, name="differing")
        states = ReplayScannerSweepState.objects.for_team(self.team.id)
        states.filter(pk=missing.pk).delete()
        states.filter(pk=differing.pk).update(sweep_throttle_factor=9, filter_error="stale")

        assert sweep_state_drift() == {"missing": 1, "sweep_throttle_factor": 1, "filter_error": 1}

        states.filter(pk=differing.pk).update(sweep_throttle_factor=in_sync.sweep_throttle_factor, filter_error=None)
        missing.save()
        assert sweep_state_drift() == {}

    def test_deleting_a_scanner_deletes_its_sweep_state(self) -> None:
        scanner = make_scanner(self.team)

        scanner.delete()

        assert not ReplayScannerSweepState.objects.for_team(self.team.id).exists()


class TestReplayObservation(BaseTest):
    def _create_scanner(self, **overrides) -> ReplayScanner:
        return make_scanner(self.team, **overrides)

    def _create_observation(self, scanner: ReplayScanner, session_id: str = "abc-123") -> ReplayObservation:
        return make_observation(scanner, session_id=session_id)

    def test_create_with_required_fields(self) -> None:
        scanner = self._create_scanner()
        obs = self._create_observation(scanner)
        self.assertEqual(obs.status, ObservationStatus.PENDING)
        self.assertEqual(obs.error_reason, "")
        self.assertEqual(obs.workflow_id, "")
        self.assertIsNone(obs.started_at)
        self.assertIsNone(obs.completed_at)

    def test_unique_scanner_session(self) -> None:
        scanner = self._create_scanner()
        self._create_observation(scanner, session_id="s1")
        with self.assertRaises(IntegrityError):
            self._create_observation(scanner, session_id="s1")

    def test_same_session_different_scanners_allowed(self) -> None:
        scanner_a = self._create_scanner()
        scanner_b = ReplayScanner.objects.create(
            team=self.team,
            name="other-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "test"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        self._create_observation(scanner_a, session_id="shared-session")
        self._create_observation(scanner_b, session_id="shared-session")

    def test_observation_cascade_deletes_with_scanner(self) -> None:
        scanner = self._create_scanner()
        self._create_observation(scanner)
        scanner_id = scanner.id
        scanner.delete()
        self.assertEqual(ReplayObservation.objects.filter(scanner_id=scanner_id).count(), 0)

    def test_team_id_auto_populated_from_scanner(self) -> None:
        scanner = self._create_scanner()
        obs = ReplayObservation.objects.create(
            scanner=scanner,
            session_id="auto-team",
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        self.assertEqual(obs.team_id, scanner.team_id)

    def test_mismatched_team_rejected(self) -> None:
        scanner = self._create_scanner()
        other_team = self.organization.teams.create(name="other")
        with self.assertRaises(ValueError):
            ReplayObservation.objects.create(
                scanner=scanner,
                team=other_team,
                session_id="mismatch",
                scanner_snapshot=_snapshot_for(scanner),
                triggered_by=ObservationTrigger.SCHEDULE,
            )

    @parameterized.expand(
        [
            ("pending_with_completed_at", ObservationStatus.PENDING, True, True),
            ("succeeded_without_completed_at", ObservationStatus.SUCCEEDED, False, True),
            ("succeeded_with_completed_at", ObservationStatus.SUCCEEDED, True, False),
        ]
    )
    def test_completed_at_status_invariant(
        self, label: str, status: str, has_completed_at: bool, expect_error: bool
    ) -> None:
        scanner = self._create_scanner()
        kwargs: dict = {
            "scanner": scanner,
            "session_id": label,
            "scanner_snapshot": _snapshot_for(scanner),
            "triggered_by": ObservationTrigger.SCHEDULE,
            "status": status,
        }
        if has_completed_at:
            kwargs["completed_at"] = timezone.now()
        if expect_error:
            with self.assertRaises(IntegrityError):
                ReplayObservation.objects.create(**kwargs)
        else:
            ReplayObservation.objects.create(**kwargs)

    def test_team_delete_cascades_to_scanner_and_observations(self) -> None:
        other_team = self.organization.teams.create(name="cascade-target")
        scanner = ReplayScanner.objects.create(
            team=other_team,
            name="doomed",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "test"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        self._create_observation(scanner, session_id="doomed-session")
        scanner_id = scanner.id
        other_team.delete()
        self.assertFalse(ReplayScanner.objects.filter(id=scanner_id).exists())
        self.assertEqual(ReplayObservation.objects.filter(scanner_id=scanner_id).count(), 0)

    def test_user_delete_nulls_triggered_by_user(self) -> None:
        from django.contrib.auth import get_user_model

        ephemeral = get_user_model().objects.create_user(email="ephemeral@example.com", password="x", first_name="Eph")
        scanner = self._create_scanner()
        obs = ReplayObservation.objects.create(
            scanner=scanner,
            session_id="user-cascade",
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
            triggered_by_user=ephemeral,
        )
        self.assertEqual(obs.triggered_by_user_id, ephemeral.id)
        ephemeral.delete()
        obs.refresh_from_db()
        self.assertIsNone(obs.triggered_by_user_id)

    def test_scanner_snapshot_immutable_to_scanner_edits(self) -> None:
        scanner = self._create_scanner(scanner_config={"prompt": "original"})
        obs = self._create_observation(scanner, session_id="snap-test")
        self.assertEqual(obs.scanner_snapshot["scanner_config"], {"prompt": "original"})
        scanner.scanner_config = {"prompt": "edited"}
        scanner.save()
        obs.refresh_from_db()
        self.assertEqual(obs.scanner_snapshot["scanner_config"], {"prompt": "original"})


class TestScannerCreditLimit(APIBaseTest):
    def _scanner(self, **kwargs: object) -> ReplayScanner:
        return ReplayScanner.objects.create(
            team=self.team,
            name=f"limit-scanner-{ReplayScanner.objects.count()}",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
            **kwargs,
        )

    def test_defaults_to_none(self) -> None:
        assert self._scanner().credit_limit is None

    @parameterized.expand([("zero", 0), ("negative", -5)])
    def test_full_clean_rejects_non_positive(self, _name: str, limit: int) -> None:
        scanner = ReplayScanner(
            team=self.team,
            name="limit-validator-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
            credit_limit=limit,
        )
        with self.assertRaises(ValidationError) as ctx:
            scanner.full_clean()
        assert "credit_limit" in ctx.exception.message_dict

    @parameterized.expand([("zero", 0), ("negative", -5)])
    def test_database_rejects_non_positive_limit(self, _name: str, limit: int) -> None:
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReplayScanner.objects.filter(pk=self._scanner().pk).update(credit_limit=limit)

    def test_database_accepts_null_limit_on_update(self) -> None:
        scanner = self._scanner(credit_limit=10)
        ReplayScanner.objects.filter(pk=scanner.pk).update(credit_limit=None)
        scanner.refresh_from_db()
        assert scanner.credit_limit is None

    def test_changing_the_limit_does_not_bump_scanner_version_or_stale_the_estimate(self) -> None:
        scanner = self._scanner()
        ReplayScanner.objects.filter(pk=scanner.pk).update(
            estimated_monthly_observations=100, estimated_at=timezone.now()
        )
        scanner.refresh_from_db()
        version_before, estimated_at_before = scanner.scanner_version, scanner.estimated_at

        scanner.credit_limit = 500
        scanner.save()
        scanner.refresh_from_db()

        assert scanner.scanner_version == version_before
        assert scanner.estimated_at == estimated_at_before


class TestTargetedRecordingsQuery(BaseTest):
    def test_no_targeting_clears_a_stale_exposure_filter_in_the_query(self) -> None:
        # A query saved before the write-guard (or after targeting was removed) can still carry an
        # experiment_exposure that nothing access-checks. Since the sweep runs the derived query as the
        # creator, an untouched blob would run an unauthorized exposure filter — so it must be cleared.
        scanner = make_scanner(
            self.team,
            query={"kind": "RecordingsQuery", "experiment_exposure": {"experiment_id": 999}},
            experiment_targeting=None,
        )
        assert scanner.targeted_recordings_query().experiment_exposure is None

    def test_targeting_sets_the_exposure_filter(self) -> None:
        # The legacy column's singular `variant` arrives as a one-item `variants`, because the
        # scope shape has only the plural. `resolve_exposure_linkage` folds `variant` into the
        # same one-item list, so both narrow to the same population.
        scanner = make_scanner(
            self.team, query={"kind": "RecordingsQuery"}, experiment_targeting={"experiment_id": 42, "variant": "test"}
        )
        exposure = scanner.targeted_recordings_query().experiment_exposure
        assert exposure is not None
        assert exposure.experiment_id == 42
        assert exposure.variant is None
        assert exposure.variants == ["test"]

    def test_a_scanner_narrowed_only_by_the_scope_column_gets_an_exposure_filter(self) -> None:
        # The regression this guards: reading the legacy stores here returns None for a scope-only
        # scanner, so it sweeps every session its filters match and spends credits on all of them.
        scanner = make_scanner(
            self.team,
            query={"kind": "RecordingsQuery"},
            experiment_targeting=None,
            scope={"kind": "experiment", "experiment_id": 42, "variants": ["control", "test"]},
        )
        exposure = scanner.targeted_recordings_query().experiment_exposure
        assert exposure is not None
        assert exposure.experiment_id == 42
        assert exposure.variants == ["control", "test"]

    def test_the_experiment_type_reads_its_scope_from_scanner_config(self) -> None:
        # The experiment type carries no experiment_targeting column value; a sweep that kept
        # reading only the column would scan the team's whole replay population.
        scanner = make_scanner(
            self.team,
            scanner_type=ScannerType.EXPERIMENT,
            scanner_config={"prompt": "p", "experiment_id": 42, "variants": ["control", "test"]},
            query={"kind": "RecordingsQuery"},
        )
        exposure = scanner.targeted_recordings_query().experiment_exposure
        assert exposure is not None
        assert exposure.experiment_id == 42
        assert exposure.variants == ["control", "test"]
