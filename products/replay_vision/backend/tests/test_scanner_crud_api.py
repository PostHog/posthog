from datetime import UTC, datetime, timedelta
from typing import Any, cast

import time_machine
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework.exceptions import ValidationError as DRFValidationError

from posthog.api.tagged_item import set_tags_on_object
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog, changes_between
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.tagged_item import TaggedItem

from products.replay_vision.backend.activity_log_config import replay_scanner_machine_fields
from products.replay_vision.backend.api.scanners.scanner_serializer import ReplayScannerSerializer
from products.replay_vision.backend.experiment_launch import start_scanners_of_launched_experiments
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_scanner import (
    ReplayScanner,
    ScannerModel,
    ScannerOrigin,
    ScannerProvider,
    ScannerType,
)
from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.queries.scanner_candidate_query import SETTLE_INTERVAL
from products.replay_vision.backend.scanner_access import recording_viewer_access
from products.replay_vision.backend.tests.helpers import (
    FROZEN_TIME,
    TEST_FREE_CREDITS,
    _VisionAPITestCase,
    create_experiment,
    snapshot_for as _snapshot_for,
)
from products.signals.backend.facade.api import (
    SignalSourceSliceOutcomes,
    SignalSourceSlicePullRequest,
    SignalSourceSliceReport,
)
from products.signals.backend.models import SignalSourceConfig


class TestReplayScannerViewSet(_VisionAPITestCase):
    def test_create_minimal(self) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "checkout-monitor",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "did checkout complete?"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.json())
        body = resp.json()
        self.assertEqual(body["name"], "checkout-monitor")
        self.assertTrue(body["enabled"])
        self.assertEqual(body["sampling_rate"], 1.0)
        self.assertEqual(body["scanner_version"], 1)
        self.assertEqual(body["created_by"]["id"], self.user.id)

    def test_create_seeds_sweep_watermark_a_settle_interval_back(self) -> None:
        # The watermark starts one settle-interval before creation so the first sweep isn't a ~settle-interval cold start.
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "watermark-seed",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "did checkout complete?"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.json())
        scanner = ReplayScanner.objects.get(pk=resp.json()["id"])
        self.assertAlmostEqual(
            scanner.created_at - scanner.sweep_state.last_swept_at, SETTLE_INTERVAL, delta=timedelta(seconds=5)
        )

    @parameterized.expand(["name", "scanner_type", "scanner_config", "model"])
    def test_create_validates_required_field(self, missing_field: str) -> None:
        payload = {
            "name": f"missing-{missing_field}",
            "scanner_type": ScannerType.MONITOR,
            "scanner_config": {"prompt": "p"},
            "model": ScannerModel.GEMINI_3_8_FLASH,
        }
        del payload[missing_field]
        resp = self.client.post(self.scanners_url, data=payload, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["attr"], missing_field)

    def test_create_round_trips_provider(self) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "explicit-provider",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "p"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
                "provider": ScannerProvider.GOOGLE,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["provider"], ScannerProvider.GOOGLE)

    @parameterized.expand([("below", -0.1), ("above", 1.5), ("below_sampling_precision", 0.00005)])
    def test_create_rejects_out_of_range_sampling_rate(self, _label: str, value: float) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": f"rate-{value}",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "p"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
                "sampling_rate": value,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["attr"], "sampling_rate")

    @parameterized.expand([("paused", 0.0), ("precision_floor", 0.0001)])
    def test_create_accepts_sampling_rate_boundaries(self, _label: str, value: float) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": f"rate-ok-{value}",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "p"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
                "sampling_rate": value,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["sampling_rate"], value)

    @parameterized.expand([("create",), ("turn_on",)])
    def test_without_ai_consent_returns_tagged_400(self, action: str) -> None:
        # The code is a contract the experiment wizard reads to keep this expected 400 out of error
        # tracking, so it must stay stable, not just the status.
        scanner = self._create_scanner(enabled=False)
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        if action == "create":
            resp = self.client.post(
                self.scanners_url,
                data={
                    "name": "needs-consent",
                    "scanner_type": ScannerType.MONITOR,
                    "scanner_config": {"prompt": "p"},
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                },
                format="json",
            )
        else:
            resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", {"enabled": True}, format="json")
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["code"], "ai_data_processing_not_approved")

    @parameterized.expand(
        [
            ("creator_left_without_take_over", True, False, "admin", "scanner_creator_lost_access", False, False),
            ("creator_left_with_take_over", True, True, "admin", None, True, True),
            ("taker_cannot_view_recordings", True, True, "no_recordings", "invalid_input", False, False),
            ("taker_cannot_manage_access", True, True, "member", "invalid_input", False, False),
            ("creator_still_member_ignores_take_over", False, True, "member", None, True, False),
        ]
    )
    def test_turning_on_a_scanner_whose_creator_lost_access_needs_an_explicit_take_over(
        self,
        _name: str,
        creator_left: bool,
        take_over: bool,
        taker: str,
        error_code: str | None,
        enabled: bool,
        taken_over: bool,
    ) -> None:
        if taker != "member":
            self.organization_membership.level = OrganizationMembership.Level.ADMIN
            self.organization_membership.save()
        creator = User.objects.create_user(email="creator@example.com", password="x", first_name="c")
        if not creator_left:
            self.organization.members.add(creator)
        scanner = self._create_scanner(enabled=False, created_by=creator)

        with patch(
            "products.replay_vision.backend.api.scanners.scanner_serializer.recording_viewer_access",
            side_effect=(lambda *_: None) if taker == "no_recordings" else None,
            wraps=recording_viewer_access,
        ):
            resp = self.client.patch(
                f"{self.scanners_url}{scanner.id}/", {"enabled": True, "take_over_as_creator": take_over}, format="json"
            )

        self.assertEqual(resp.status_code, 400 if error_code else 200, resp.json())
        if error_code:
            self.assertEqual(resp.json()["code"], error_code)
        scanner.refresh_from_db()
        self.assertEqual(scanner.enabled, enabled)
        self.assertEqual(scanner.created_by, self.user if taken_over else creator)

    def test_create_duplicate_name_rejected(self) -> None:
        self._create_scanner(name="dup")
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "dup",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "p"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_unique_name_clash_at_the_database_is_a_name_error(self) -> None:
        self._create_scanner(name="dup")
        with self.assertRaises(IntegrityError) as clash, transaction.atomic():
            self._create_scanner(name="dup")

        with self.assertRaises(DRFValidationError) as raised:
            ReplayScannerSerializer._reraise_unique_name_violation(clash.exception)
        self.assertIn("name", cast(dict, raised.exception.detail))

    def test_goal_is_kept_on_create_and_ignored_on_update(self) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "with-goal",
                "goal": "find where people give up in billing",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "p"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.json())
        scanner_id = resp.json()["id"]

        patch_resp = self.client.patch(f"{self.scanners_url}{scanner_id}/", data={"goal": "rewritten"}, format="json")

        self.assertEqual(patch_resp.status_code, 200, patch_resp.json())
        self.assertEqual(ReplayScanner.objects.get(id=scanner_id).goal, "find where people give up in billing")

    def test_list_survives_a_scanner_without_sweep_state(self) -> None:
        # One broken row must not turn the team's whole scanner list into a 500.
        healthy = self._create_scanner(name="healthy")
        broken = self._create_scanner(name="broken")
        ReplayScannerSweepState.objects.for_team(self.team.id).filter(pk=broken.pk).delete()

        resp = self.client.get(self.scanners_url)

        self.assertEqual(resp.status_code, 200, resp.content)
        by_id = {row["id"]: row for row in resp.json()["results"]}
        self.assertEqual(set(by_id), {str(healthy.id), str(broken.id)})
        self.assertIsNone(by_id[str(broken.id)]["estimated_monthly_observations"])

    def test_list_returns_only_team_scanners(self) -> None:
        self._create_scanner(name="ours")
        other_org = Organization.objects.create(name="other")
        other_team = Team.objects.create(organization=other_org, name="other-team")
        ReplayScanner.objects.create(
            team=other_team,
            name="theirs",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        resp = self.client.get(self.scanners_url)
        self.assertEqual(resp.status_code, 200)
        names = [r["name"] for r in resp.json()["results"]]
        self.assertEqual(names, ["ours"])

    def test_retrieve(self) -> None:
        scanner = self._create_scanner()
        resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["id"], str(scanner.id))

    def test_patch_bumps_scanner_version_on_tracked_change(self) -> None:
        scanner = self._create_scanner()
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"sampling_rate": 0.5},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["scanner_version"], 2)
        self.assertEqual(resp.json()["sampling_rate"], 0.5)

    def test_patch_does_not_bump_on_metadata_change(self) -> None:
        scanner = self._create_scanner()
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"description": "now described"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["scanner_version"], 1)

    @parameterized.expand(
        [
            ("monitor", ScannerType.MONITOR, {"prompt": "p"}),
            ("monitor-allow-inconclusive", ScannerType.MONITOR, {"prompt": "p", "allow_inconclusive": True}),
            ("classifier", ScannerType.CLASSIFIER, {"prompt": "p", "tags": ["a", "b"]}),
            ("scorer", ScannerType.SCORER, {"prompt": "p", "scale": {"min": 0, "max": 10}}),
            ("summarizer", ScannerType.SUMMARIZER, {"prompt": "p"}),
        ]
    )
    def test_create_accepts_valid_scanner_config_per_type(
        self, label: str, scanner_type: ScannerType, scanner_config: dict
    ) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": f"valid-{label}",
                "scanner_type": scanner_type,
                "scanner_config": scanner_config,
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.json())

    def test_experiment_scanner_create_validates_the_experiment(self) -> None:
        # The type is unusable without a resolvable exposed population, so the write path must
        # refuse a draft experiment and an unknown variant with the linkage's own message, and
        # must keep the experiment out of the legacy targeting column.
        launched = create_experiment(self.team, "launched-flag", launched=True, variants=["control", "test"])
        draft = create_experiment(self.team, "draft-flag", variants=["control", "test"])

        def post(name: str, experiment_id: int, **config_overrides: Any) -> Any:
            return self.client.post(
                self.scanners_url,
                data={
                    "name": name,
                    "scanner_type": ScannerType.EXPERIMENT,
                    "scanner_config": {"prompt": "p", "experiment_id": experiment_id, **config_overrides},
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                },
                format="json",
            )

        draft_resp = post("draft-scanner", draft.id)
        self.assertEqual(draft_resp.status_code, 400, draft_resp.json())
        self.assertIn("hasn't launched", draft_resp.json()["detail"])

        unknown_variant = post("unknown-variant", launched.id, variants=["control", "nope"])
        self.assertEqual(unknown_variant.status_code, 400, unknown_variant.json())
        self.assertIn("not a variant", unknown_variant.json()["detail"])

        valid = post("experiment-scanner", launched.id, variants=["test"])
        self.assertEqual(valid.status_code, 201, valid.json())
        scanner = ReplayScanner.objects.get(id=valid.json()["id"])
        self.assertEqual(scanner.experiment_scope(), {"experiment_id": launched.id, "variants": ["test"]})
        exposure = scanner.targeted_recordings_query().experiment_exposure
        assert exposure is not None
        self.assertEqual(exposure.variants, ["test"])

        with_column = self.client.post(
            self.scanners_url,
            data={
                "name": "column-on-experiment-type",
                "scanner_type": ScannerType.EXPERIMENT,
                "scanner_config": {"prompt": "p", "experiment_id": launched.id},
                "model": ScannerModel.GEMINI_3_8_FLASH,
                "experiment_targeting": {"experiment_id": launched.id},
            },
            format="json",
        )
        self.assertEqual(with_column.status_code, 400, with_column.json())
        self.assertEqual(with_column.json()["attr"], "experiment_targeting")

    @patch("products.replay_vision.backend.api.scanners.scanner_serializer.scope_api_enabled", return_value=True)
    def test_a_scope_saved_off_on_a_draft_experiment_is_accepted(self, _scope_flag: Any) -> None:
        # PostHog offers "Set up experiment scanner" right after an experiment is created, while it
        # is still a draft. The experiment type accepts that (the test below), so the scope has to
        # as well, or the flag flip turns a working flow into a 400.
        draft = create_experiment(self.team, "scope-waiting-flag", variants=["control", "test"])
        launched = create_experiment(self.team, "scope-live-flag", variants=["control", "test"], launched=True)

        def post(name: str, experiment_id: int, *, enabled: bool, **scope_overrides: Any) -> Any:
            return self.client.post(
                self.scanners_url,
                data={
                    "name": name,
                    "scanner_type": ScannerType.SUMMARIZER,
                    "scanner_config": {"prompt": "p", "length": "medium"},
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                    "enabled": enabled,
                    "scope": {
                        "kind": "experiment",
                        "experiment_id": experiment_id,
                        "variants": ["control", "test"],
                        "start_on_launch": True,
                        **scope_overrides,
                    },
                },
                format="json",
            )

        waiting = post("scope-waiting", draft.id, enabled=False)
        self.assertEqual(waiting.status_code, 201, waiting.json())
        self.assertTrue(waiting.json()["scope"]["start_on_launch"])

        enabled_on_draft = post("scope-enabled-on-draft", draft.id, enabled=True)
        self.assertEqual(enabled_on_draft.status_code, 400, enabled_on_draft.json())
        self.assertIn("hasn't launched", enabled_on_draft.json()["detail"])

        # A draft cannot answer the exposure read, but it can answer this, so an unwatchable scope
        # is still refused rather than deferred to launch.
        unknown_variant = post("scope-unknown-variant", draft.id, enabled=False, variants=["nope"])
        self.assertEqual(unknown_variant.status_code, 400, unknown_variant.json())
        self.assertIn("not a variant", unknown_variant.json()["detail"])

        on_launched = post("scope-on-launched", launched.id, enabled=False)
        self.assertEqual(on_launched.status_code, 201, on_launched.json())
        self.assertNotIn("start_on_launch", on_launched.json()["scope"])

        # An enable leaves the scope unchanged, so the launch check inside the scope validation is
        # skipped for that edit and has to be made again here.
        early_enable = self.client.patch(
            f"{self.scanners_url}{waiting.json()['id']}/", data={"enabled": True}, format="json"
        )
        self.assertEqual(early_enable.status_code, 400, early_enable.json())
        self.assertEqual(early_enable.json()["attr"], "enabled")

        # Turning it on by hand instead has to consume the marker too, or turning the scanner off
        # later and relaunching the experiment would start it again against its owner's intent.
        by_hand = post("scope-enabled-by-hand", launched.id, enabled=False, start_on_launch=True)
        self.assertEqual(by_hand.status_code, 201, by_hand.json())
        by_hand_id = by_hand.json()["id"]
        ReplayScanner.objects.filter(id=by_hand_id).update(scope={**by_hand.json()["scope"], "start_on_launch": True})
        enabled = self.client.patch(f"{self.scanners_url}{by_hand_id}/", data={"enabled": True}, format="json")
        self.assertEqual(enabled.status_code, 200, enabled.json())
        self.assertNotIn("start_on_launch", ReplayScanner.objects.get(id=by_hand_id).scope)

        # Accepting the save is only half of it: the receiver reads the marker out of whichever
        # store holds the experiment, so a scope-based scanner has to start like a legacy one.
        launch = self.client.post(f"/api/projects/{self.team.id}/experiments/{draft.id}/launch/")
        self.assertEqual(launch.status_code, 200, launch.json())
        started = ReplayScanner.objects.get(id=waiting.json()["id"])
        self.assertTrue(started.enabled)
        self.assertNotIn("start_on_launch", started.scope)
        self.assertEqual(started.scope["experiment_id"], draft.id)

    def test_experiment_scanner_saved_off_on_a_draft_turns_on_at_launch(self) -> None:
        draft = create_experiment(self.team, "waiting-flag", variants=["control", "test"])
        other_draft = create_experiment(self.team, "other-draft-flag", variants=["control", "test"])

        def post(name: str, experiment_id: int, *, enabled: bool, **config_overrides: Any) -> Any:
            return self.client.post(
                self.scanners_url,
                data={
                    "name": name,
                    "scanner_type": ScannerType.EXPERIMENT,
                    "scanner_config": {
                        "prompt": "p",
                        "experiment_id": experiment_id,
                        "start_on_launch": True,
                        **config_overrides,
                    },
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                    "enabled": enabled,
                },
                format="json",
            )

        enabled_on_draft = post("enabled-on-draft", draft.id, enabled=True)
        self.assertEqual(enabled_on_draft.status_code, 400, enabled_on_draft.json())
        self.assertIn("hasn't launched", enabled_on_draft.json()["detail"])

        unknown_variant = post("unknown-variant-on-draft", draft.id, enabled=False, variants=["nope"])
        self.assertEqual(unknown_variant.status_code, 400, unknown_variant.json())
        self.assertIn("not a variant", unknown_variant.json()["detail"])

        waiting = post("waiting", draft.id, enabled=False)
        self.assertEqual(waiting.status_code, 201, waiting.json())
        other = post("waiting-on-other-draft", other_draft.id, enabled=False)
        self.assertEqual(other.status_code, 201, other.json())
        departed_creator = post("waiting-without-a-creator", draft.id, enabled=False)
        ReplayScanner.objects.filter(id=departed_creator.json()["id"]).update(
            created_by=User.objects.create_user(email="departed@example.com", password="x", first_name="d")
        )

        early_enable = self.client.patch(
            f"{self.scanners_url}{waiting.json()['id']}/", data={"enabled": True}, format="json"
        )
        self.assertEqual(early_enable.status_code, 400, early_enable.json())
        self.assertEqual(early_enable.json()["attr"], "enabled")

        launch = self.client.post(f"/api/projects/{self.team.id}/experiments/{draft.id}/launch/")
        self.assertEqual(launch.status_code, 200, launch.json())

        started = ReplayScanner.objects.get(id=waiting.json()["id"])
        self.assertTrue(started.enabled)
        self.assertNotIn("start_on_launch", started.scanner_config)
        self.assertFalse(ReplayScanner.objects.get(id=other.json()["id"]).enabled)
        never_started = ReplayScanner.objects.get(id=departed_creator.json()["id"])
        self.assertFalse(never_started.enabled)
        self.assertTrue(never_started.scanner_config["start_on_launch"])

        # Setting a start date on a draft also launches it, through the experiment update path.
        patch_launch = self.client.patch(
            f"/api/projects/{self.team.id}/experiments/{other_draft.id}/",
            data={"start_date": "2026-09-01T00:00:00Z"},
            format="json",
        )
        self.assertEqual(patch_launch.status_code, 200, patch_launch.json())
        self.assertTrue(ReplayScanner.objects.get(id=other.json()["id"]).enabled)

    def test_stale_save_after_launch_drops_the_start_on_launch_marker(self) -> None:
        draft = create_experiment(self.team, "stale-form-flag", variants=["control", "test"])
        config = {"prompt": "p", "experiment_id": draft.id, "start_on_launch": True}
        created = self.client.post(
            self.scanners_url,
            data={
                "name": "stale-form",
                "scanner_type": ScannerType.EXPERIMENT,
                "scanner_config": config,
                "model": ScannerModel.GEMINI_3_8_FLASH,
                "enabled": False,
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.json())
        scanner_url = f"{self.scanners_url}{created.json()['id']}/"
        launch = self.client.post(f"/api/projects/{self.team.id}/experiments/{draft.id}/launch/")
        self.assertEqual(launch.status_code, 200, launch.json())
        self.client.patch(scanner_url, data={"enabled": False}, format="json")

        stale = self.client.patch(scanner_url, data={"enabled": False, "scanner_config": config}, format="json")
        self.assertEqual(stale.status_code, 200, stale.json())

        scanner = ReplayScanner.objects.get(id=created.json()["id"])
        self.assertNotIn("start_on_launch", scanner.scanner_config)
        start_scanners_of_launched_experiments()
        scanner.refresh_from_db()
        self.assertFalse(scanner.enabled)

    def test_experiment_scanner_experiment_is_fixed_after_creation(self) -> None:
        # Retargeting would mix two experiments' populations under one scanner's history and
        # readouts, so it is a new scanner, not an edit; `variants` stays editable.
        watched = create_experiment(self.team, "watched-flag", launched=True, variants=["control", "test"])
        other = create_experiment(self.team, "other-flag", launched=True, variants=["control", "test"])
        scanner = self._create_scanner(
            name="fixed-experiment",
            scanner_type=ScannerType.EXPERIMENT,
            scanner_config={"prompt": "p", "experiment_id": watched.id},
        )

        retarget = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scanner_config": {"prompt": "p", "experiment_id": other.id}},
            format="json",
        )
        self.assertEqual(retarget.status_code, 400, retarget.json())
        self.assertIn("fixed after creation", retarget.json()["detail"])

        narrowed = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scanner_config": {"prompt": "sharper", "variants": ["test"]}},
            format="json",
        )
        self.assertEqual(narrowed.status_code, 200, narrowed.json())
        scanner.refresh_from_db()
        self.assertEqual(
            scanner.scanner_config, {"prompt": "sharper", "variants": ["test"], "experiment_id": watched.id}
        )

    @parameterized.expand(
        [
            ("classifier_without_tags", ScannerType.CLASSIFIER, {"prompt": "p"}),
            ("classifier_empty_tags", ScannerType.CLASSIFIER, {"prompt": "p", "tags": []}),
            ("scorer_inverted_scale", ScannerType.SCORER, {"prompt": "p", "scale": {"min": 10, "max": 0}}),
            ("monitor_missing_prompt", ScannerType.MONITOR, {}),
            ("not_a_dict", ScannerType.MONITOR, "just a string"),
        ]
    )
    def test_create_rejects_invalid_scanner_config_per_type(
        self, label: str, scanner_type: ScannerType, scanner_config: Any
    ) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": f"invalid-{label}",
                "scanner_type": scanner_type,
                "scanner_config": scanner_config,
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "scanner_config")

    @parameterized.expand(
        [
            (
                "classifier_empty_tags",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": []},
                "Add at least one category.",
            ),
            (
                "classifier_missing_tags",
                ScannerType.CLASSIFIER,
                {"prompt": "p"},
                "Add at least one category.",
            ),
            (
                "classifier_blank_tag",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": ["bug", "   "]},
                "Categories can't be blank.",
            ),
            (
                "classifier_duplicate_tags",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": ["Bug", "bug"]},
                "Categories must be unique: 'Bug' and 'bug' are the same category.",
            ),
            (
                "classifier_slug_colliding_tags",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": ["login issue", "login_issue"]},
                "Categories must be unique: 'login issue' and 'login_issue' are the same category.",
            ),
            (
                "classifier_tag_without_alphanumerics",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": ["!!!"]},
                "Categories must contain letters or numbers.",
            ),
            (
                "monitor_missing_prompt",
                ScannerType.MONITOR,
                {},
                "Prompt is required.",
            ),
            (
                "monitor_explicit_null_prompt",
                ScannerType.MONITOR,
                {"prompt": None},
                "Prompt is required.",
            ),
            (
                "scorer_inverted_scale",
                ScannerType.SCORER,
                {"prompt": "p", "scale": {"min": 10, "max": 0}},
                "Scale max must be greater than min.",
            ),
            (
                "scorer_missing_scale",
                ScannerType.SCORER,
                {"prompt": "p"},
                "Scale is required.",
            ),
            (
                "experiment_missing_experiment",
                ScannerType.EXPERIMENT,
                {"prompt": "p"},
                "Experiment is required.",
            ),
            (
                "experiment_empty_variants",
                ScannerType.EXPERIMENT,
                {"prompt": "p", "experiment_id": 1, "variants": []},
                "Variants must be a non-empty list, or null to watch every variant.",
            ),
            (
                "experiment_duplicate_variants",
                ScannerType.EXPERIMENT,
                {"prompt": "p", "experiment_id": 1, "variants": ["test", "test"]},
                "Variants must be unique.",
            ),
            (
                "not_a_dict",
                ScannerType.MONITOR,
                "just a string",
                "Scanner configuration must be a JSON object.",
            ),
            (
                "oversized_prompt",
                ScannerType.MONITOR,
                {"prompt": "p" * 20_001},
                "Prompt can be at most 20,000 characters.",
            ),
            (
                "too_many_tags",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": [f"tag-{i}" for i in range(101)]},
                "You can have at most 100 categories.",
            ),
            (
                "overlong_tag",
                ScannerType.CLASSIFIER,
                {"prompt": "p", "tags": ["ok", "x" * 101]},
                "Categories can be at most 100 characters.",
            ),
            (
                "unknown_config_key",
                ScannerType.MONITOR,
                {"prompt": "p", "alow_inconclusive": True},
                "Unknown scanner configuration keys: alow_inconclusive.",
            ),
            (
                "per_scan_field_in_config",
                ScannerType.SUMMARIZER,
                {"prompt": "p", "chapter_target": 50},
                "Unknown scanner configuration keys: chapter_target.",
            ),
            # A saved value would fake the variant or hypothesis in every scan's prompt.
            (
                "experiment_scan_time_keys",
                ScannerType.EXPERIMENT,
                {"prompt": "p", "experiment_id": 1, "session_variant": "test", "experiment_context": {}},
                "Unknown scanner configuration keys: experiment_context, session_variant.",
            ),
            # Learned rules are loaded per scan; a saved value would inject rules nobody's ratings produced.
            (
                "learned_rules_in_config",
                ScannerType.MONITOR,
                {"prompt": "p", "project_rules": ["Avoid: x"], "scanner_rules": ["Avoid: y"]},
                "Unknown scanner configuration keys: project_rules, scanner_rules.",
            ),
        ]
    )
    def test_validation_returns_specific_message_per_invalid_config(
        self, label: str, scanner_type: ScannerType, scanner_config: Any, expected_detail: str
    ) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": f"invalid-{label}",
                "scanner_type": scanner_type,
                "scanner_config": scanner_config,
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        body = resp.json()
        detail = body.get("detail", "")
        self.assertNotIn("validation error for", detail)
        self.assertNotIn("errors.pydantic.dev", detail)
        self.assertNotIn("input_value=", detail)
        self.assertEqual(detail, expected_detail)

    def test_patch_rejects_scanner_type_change(self) -> None:
        scanner = self._create_scanner()
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scanner_type": ScannerType.CLASSIFIER, "scanner_config": {"prompt": "p", "tags": ["x"]}},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "scanner_type")
        self.assertIn("fixed after creation", resp.json()["detail"])

    def test_patch_accepts_same_scanner_type(self) -> None:
        scanner = self._create_scanner()
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scanner_type": scanner.scanner_type, "scanner_config": {"prompt": "still a monitor"}},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.json())

    def test_patching_the_credit_limit_persists_and_rejects_zero(self) -> None:
        scanner = self._create_scanner()
        url = f"{self.scanners_url}{scanner.id}/"

        resp = self.client.patch(url, data={"credit_limit": 500}, format="json")
        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.credit_limit, 500)

        resp = self.client.patch(url, data={"credit_limit": 0}, format="json")
        self.assertEqual(resp.status_code, 400, resp.json())

    def test_changing_the_credit_limit_rearms_the_limit_notification(self) -> None:
        # The scanner already notified this period; raising the limit makes the next exhaustion news
        # again, while an unrelated edit leaves the stamp alone.
        scanner = self._create_scanner()
        stamp = datetime(2026, 8, 1, tzinfo=UTC)
        ReplayScanner.objects.filter(pk=scanner.pk).update(credit_limit=500)
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(limit_notified_period_start=stamp)
        url = f"{self.scanners_url}{scanner.id}/"

        resp = self.client.patch(url, data={"name": "renamed, limit untouched"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.sweep_state.limit_notified_period_start, stamp)

        resp = self.client.patch(url, data={"credit_limit": 1_000}, format="json")
        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertIsNone(scanner.sweep_state.limit_notified_period_start)

    def test_create_accepts_valid_query(self) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "with-query",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "p"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
                "query": {"filter_test_accounts": True},
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.json())
        self.assertEqual(resp.json()["query"], {"filter_test_accounts": True})

    def test_create_strips_date_and_result_fields_from_query(self) -> None:
        # The schedule controls time, not the user.
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "stripped",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "p"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
                "query": {
                    "date_from": "-7d",
                    "date_to": "-1d",
                    "filter_test_accounts": True,
                    "response": {"results": [], "has_next": False},
                },
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.json())
        body_query = resp.json()["query"]
        self.assertNotIn("response", body_query)
        self.assertNotIn("date_from", body_query)
        self.assertNotIn("date_to", body_query)
        self.assertEqual(body_query["filter_test_accounts"], True)

    @parameterized.expand(
        [
            ("unknown_field", {"this_field_does_not_exist": True}, "Recording filter is invalid."),
            # An oversized query is copied into every observation's snapshot, so it is capped on save.
            (
                "oversized",
                {"distinct_ids": ["x" * 1_000 for _ in range(100)]},
                "Recording filter is too large. Keep it under 50 KB.",
            ),
            # Every rule reads fields off the query, so any other shape must be refused before they run.
            ("not_an_object", ["kind", "RecordingsQuery"], "Recording filter must be a JSON object."),
            # Exposure in the query would skip experiment_targeting's access check.
            (
                "experiment_exposure",
                {"experiment_exposure": {"experiment_id": 1}},
                "Recording filter can't set experiment exposure directly. Set experiment_targeting instead.",
            ),
            (
                "replay_list_only",
                {
                    "kind": "RecordingsQuery",
                    "comment_text": {
                        "type": "recording",
                        "key": "comment_text",
                        "value": "refund",
                        "operator": "icontains",
                    },
                },
                "A scanner can't apply these recording filters: comment_text. Remove them and try again.",
            ),
            (
                "missing_action",
                {"kind": "RecordingsQuery", "actions": [{"id": 999999, "type": "actions"}]},
                "This recording filter uses action 999999, which this project doesn't have.",
            ),
        ]
    )
    def test_create_rejects_invalid_query(self, _name: str, query: object, detail: str) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "bad-query",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "p"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
                "query": query,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual((resp.json()["attr"], resp.json()["detail"]), ("query", detail))

    def test_delete(self) -> None:
        scanner = self._create_scanner()
        resp = self.client.delete(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(ReplayScanner.objects.filter(id=scanner.id).exists())

    @parameterized.expand(
        [
            ("enabled", "enabled", ["enabled-scanner"]),
            ("enabled", "disabled", ["disabled-scanner"]),
            ("enabled", "enabled,disabled", ["disabled-scanner", "enabled-scanner"]),
            ("enabled", "true", ["enabled-scanner"]),
            ("enabled", "false", ["disabled-scanner"]),
            ("enabled", "1", ["enabled-scanner"]),
            ("enabled", "0", ["disabled-scanner"]),
            ("scanner_type", ScannerType.CLASSIFIER, ["classifier-scanner"]),
            (
                "scanner_type",
                f"{ScannerType.CLASSIFIER},{ScannerType.MONITOR}",
                ["classifier-scanner", "monitor-scanner"],
            ),
            ("emits_signals", "true", ["loud"]),
        ]
    )
    def test_filterset(self, field: str, value: str, expected_names: list[str]) -> None:
        if field == "enabled":
            self._create_scanner(name="enabled-scanner")
            self._create_scanner(name="disabled-scanner", enabled=False)
        elif field == "scanner_type":
            self._create_scanner(name="monitor-scanner")
            self._create_scanner(name="classifier-scanner", scanner_type=ScannerType.CLASSIFIER)
        elif field == "emits_signals":
            self._create_scanner(name="silent")
            self._create_scanner(name="loud", emits_signals=True)
        resp = self.client.get(f"{self.scanners_url}?{field}={value}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(sorted(r["name"] for r in resp.json()["results"]), expected_names)

    @parameterized.expand(
        [
            ("enabled=bogus", "enabled"),
            ("scanner_type=does_not_exist", "scanner_type"),
            ("order_by=nope", "order_by"),
            ("created_by=alice", "created_by"),
        ]
    )
    def test_invalid_filter_or_order_returns_400(self, query: str, attr: str) -> None:
        resp = self.client.get(f"{self.scanners_url}?{query}")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json().get("attr"), attr)

    @parameterized.expand(
        [
            ("prompt match", "dead", ["beta"]),
            ("description match", "first", ["alpha"]),
            ("case-insensitive name match", "AmMa", ["gamma"]),
        ]
    )
    def test_search_matches_name_description_or_prompt(
        self, _label: str, query: str, expected_names: list[str]
    ) -> None:
        self._create_scanner(name="alpha", description="first scanner")
        self._create_scanner(name="beta", description="something else", scanner_config={"prompt": "find dead ends"})
        self._create_scanner(name="gamma", description="third")
        resp = self.client.get(f"{self.scanners_url}?search={query}")
        self.assertEqual([r["name"] for r in resp.json()["results"]], expected_names)

    def test_created_by_filter_multi_value(self) -> None:
        other_user = User.objects.create_and_join(self.team.organization, "other@example.com", "pw")
        a = self._create_scanner(name="a")
        a.created_by = self.user
        a.save(update_fields=["created_by"])
        b = self._create_scanner(name="b")
        b.created_by = other_user
        b.save(update_fields=["created_by"])
        self._create_scanner(name="c")
        resp = self.client.get(f"{self.scanners_url}?created_by={self.user.id},{other_user.id}")
        names = sorted(r["name"] for r in resp.json()["results"])
        self.assertEqual(names, ["a", "b"])

    def test_order_by_descending(self) -> None:
        self._create_scanner(name="a-scanner")
        self._create_scanner(name="b-scanner")
        resp = self.client.get(f"{self.scanners_url}?order_by=-name")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["name"] for r in resp.json()["results"]], ["b-scanner", "a-scanner"])

    def test_order_by_sampling_rate(self) -> None:
        self._create_scanner(name="low", sampling_rate=0.1)
        self._create_scanner(name="mid", sampling_rate=0.5)
        self._create_scanner(name="high", sampling_rate=1.0)
        resp = self.client.get(f"{self.scanners_url}?order_by=sampling_rate")
        self.assertEqual([r["name"] for r in resp.json()["results"]], ["low", "mid", "high"])

    def test_stats_endpoint_returns_team_wide_counts(self) -> None:
        self._create_scanner(name="m1", scanner_type=ScannerType.MONITOR, enabled=True)
        self._create_scanner(name="m2", scanner_type=ScannerType.MONITOR, enabled=False)
        self._create_scanner(name="c1", scanner_type=ScannerType.CLASSIFIER, enabled=True)
        self._create_scanner(name="s1", scanner_type=ScannerType.SCORER, enabled=False)
        resp = self.client.get(f"{self.scanners_url}stats/?enabled=enabled&scanner_type=monitor")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["total"], 4)
        self.assertEqual(body["enabled"], 2)
        self.assertEqual(body["by_type"]["monitor"], {"enabled": 1, "total": 2})
        self.assertEqual(body["by_type"]["classifier"], {"enabled": 1, "total": 1})
        self.assertEqual(body["by_type"]["scorer"], {"enabled": 0, "total": 1})
        self.assertEqual(body["by_type"]["summarizer"], {"enabled": 0, "total": 0})

    def test_stats_endpoint_respects_per_scanner_access_control(self) -> None:
        self._create_scanner(name="visible")
        hidden = self._create_scanner(name="hidden")
        self._restrict_scanner(hidden, "none")
        resp = self.client.get(f"{self.scanners_url}stats/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["total"], 1)

    def test_creators_endpoint_respects_per_scanner_access_control(self) -> None:
        other = User.objects.create_and_join(self.team.organization, "hidden@example.com", "pw")
        visible = self._create_scanner(name="visible")
        visible.created_by = self.user
        visible.save(update_fields=["created_by"])
        hidden = self._create_scanner(name="hidden")
        hidden.created_by = other
        hidden.save(update_fields=["created_by"])
        self._restrict_scanner(hidden, "none")
        resp = self.client.get(f"{self.scanners_url}creators/")
        self.assertEqual(resp.status_code, 200)
        ids = [u["id"] for u in resp.json()["creators"]]
        self.assertEqual(ids, [self.user.id])

    def test_creators_endpoint_returns_distinct_users(self) -> None:
        other = User.objects.create_and_join(self.team.organization, "other@example.com", "pw")
        a = self._create_scanner(name="a")
        a.created_by = self.user
        a.save(update_fields=["created_by"])
        b = self._create_scanner(name="b")
        b.created_by = other
        b.save(update_fields=["created_by"])
        c = self._create_scanner(name="c")
        c.created_by = self.user
        c.save(update_fields=["created_by"])
        self._create_scanner(name="d")

        resp = self.client.get(f"{self.scanners_url}creators/")
        self.assertEqual(resp.status_code, 200)
        ids = sorted(u["id"] for u in resp.json()["creators"])
        self.assertEqual(ids, sorted([self.user.id, other.id]))

    def test_order_by_created_by_falls_back_through_name_then_email(self) -> None:
        alice = User.objects.create_and_join(self.organization, "alice@example.com", None, first_name="Alice")
        bob = User.objects.create_and_join(
            self.organization, "bob@example.com", None, first_name="", last_name="Bobson"
        )
        carol = User.objects.create_and_join(self.organization, "carol@example.com", None, first_name="", last_name="")
        for owner, name in [(alice, "a"), (bob, "b"), (carol, "c")]:
            s = self._create_scanner(name=name)
            s.created_by = owner
            s.save(update_fields=["created_by"])
        resp = self.client.get(f"{self.scanners_url}?order_by=created_by")
        self.assertEqual([r["name"] for r in resp.json()["results"]], ["a", "b", "c"])

    def test_order_by_enabled(self) -> None:
        self._create_scanner(name="on")
        self._create_scanner(name="off", enabled=False)
        resp = self.client.get(f"{self.scanners_url}?order_by=-enabled")
        self.assertEqual([r["name"] for r in resp.json()["results"]], ["on", "off"])

    def _patch_deny_resource(self, denied: str):
        return patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource",
            side_effect=lambda resource, **_: resource != denied,
        )

    def _patch_deny_session_recording(self):
        return self._patch_deny_resource("session_recording")

    def test_create_rejected_without_session_recording_read(self) -> None:
        with self._patch_deny_session_recording():
            resp = self.client.post(
                self.scanners_url,
                data={
                    "name": "needs-recording-read",
                    "scanner_type": ScannerType.MONITOR,
                    "scanner_config": {"prompt": "p"},
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                },
                format="json",
            )
        self.assertEqual(resp.status_code, 403, resp.json())
        self.assertIn("session_recording", resp.json()["detail"])

    def test_patch_rejected_without_session_recording_read(self) -> None:
        scanner = self._create_scanner()
        with self._patch_deny_session_recording():
            resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"name": "renamed"}, format="json")
        self.assertEqual(resp.status_code, 403, resp.json())

    @parameterized.expand(
        [
            ("impact", "get"),
            ("affected_cohort", "post"),
            ("create_dashboard", "post"),
        ]
    )
    def test_recording_derived_action_rejected_without_session_recording_read(self, url_path: str, method: str) -> None:
        scanner = self._create_scanner()
        with self._patch_deny_session_recording():
            resp = getattr(self.client, method)(f"{self.scanners_url}{scanner.id}/{url_path}/", format="json")
        self.assertEqual(resp.status_code, 403, resp.json())
        self.assertIn("session_recording", resp.json()["detail"])

    @parameterized.expand(
        [
            ("affected_cohort", "cohort"),
            ("create_dashboard", "dashboard"),
        ]
    )
    def test_action_rejected_without_edit_access_to_what_it_creates(self, url_path: str, resource: str) -> None:
        scanner = self._create_scanner()
        with self._patch_deny_resource(resource):
            resp = self.client.post(f"{self.scanners_url}{scanner.id}/{url_path}/", format="json")
        self.assertEqual(resp.status_code, 403, resp.json())
        self.assertIn(resource, resp.json()["detail"])


@time_machine.travel(FROZEN_TIME, tick=False)
class TestScannerScoutCallerRules(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        application = OAuthApplication.objects.create(
            name="Signals scout sandbox",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            user=self.user,
        )
        self.scout_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_scanner_scout_rules_test",
            scope="signal_scout_internal:write replay_scanner:read replay_scanner:write session_recording:read",
            expires=timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
        )

    def _authenticate_as_scout(self) -> None:
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.scout_token.token}")

    def _payload(self, name: str, **extra: Any) -> dict[str, Any]:
        return {
            "name": name,
            "scanner_type": ScannerType.MONITOR,
            "scanner_config": {"prompt": "did checkout complete?"},
            "model": ScannerModel.GEMINI_3_8_FLASH,
            **extra,
        }

    def test_scout_create_without_a_credit_limit_is_rejected(self) -> None:
        self._authenticate_as_scout()

        resp = self.client.post(self.scanners_url, data=self._payload("uncapped"), format="json")

        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "credit_limit")
        self.assertFalse(ReplayScanner.objects.filter(team=self.team, name="uncapped").exists())

    @parameterized.expand(
        [
            ("within_quota", 1000, 500, 201),
            ("above_quota", 1000, 2147483647, 400),
            ("without_quota", None, 500, 400),
            ("zero_quota", 0, 500, 400),
        ]
    )
    def test_scout_create_respects_the_organization_quota(
        self, _name: str, organization_limit: int | None, credit_limit: int, expected_status: int
    ) -> None:
        self.organization.usage = {
            "replay_vision_credits": {"limit": organization_limit, "free_tier_units": TEST_FREE_CREDITS}
        }
        self.organization.save(update_fields=["usage"])
        self._authenticate_as_scout()

        resp = self.client.post(
            self.scanners_url, data=self._payload("capped", credit_limit=credit_limit), format="json"
        )

        self.assertEqual(resp.status_code, expected_status, resp.json())
        self.assertEqual(ReplayScanner.objects.filter(team=self.team, name="capped").exists(), expected_status == 201)

    @parameterized.expand(
        [
            ("credit_limit", {"credit_limit": 500}, {"credit_limit": None}, 1000, 400),
            ("free_only_without_own_limit", {"free_only": True}, {"free_only": False}, 1000, 400),
            ("free_only_with_own_limit", {"free_only": True, "credit_limit": 500}, {"free_only": False}, 1000, 200),
            (
                "free_only_with_own_limit_in_an_uncapped_org",
                {"free_only": True, "credit_limit": 500},
                {"free_only": False},
                None,
                400,
            ),
            # Disabled, but armed to start when its experiment launches, so it is about to bill.
            (
                "armed_for_launch_in_an_uncapped_org",
                {"free_only": True, "credit_limit": 500, "enabled": False, "armed_for_launch": True},
                {"free_only": False},
                None,
                400,
            ),
        ]
    )
    def test_scout_cannot_remove_a_spend_ceiling(
        self,
        _name: str,
        ceiling: dict[str, Any],
        patch_body: dict[str, Any],
        organization_limit: int | None,
        expected_status: int,
    ) -> None:
        self.organization.usage = {
            "replay_vision_credits": {"limit": organization_limit, "free_tier_units": TEST_FREE_CREDITS}
        }
        self.organization.save(update_fields=["usage"])
        ceiling = dict(ceiling)
        if ceiling.pop("armed_for_launch", False):
            experiment = create_experiment(self.team, "armed-launch", variants=["control", "test"])
            ceiling = {
                **ceiling,
                "scanner_type": ScannerType.EXPERIMENT,
                "scanner_config": {"prompt": "p", "experiment_id": experiment.id, "start_on_launch": True},
            }
        scanner = self._create_scanner(name="capped", **ceiling)
        self._authenticate_as_scout()

        resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data=patch_body, format="json")

        self.assertEqual(resp.status_code, expected_status, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.has_spend_ceiling, True)

    def test_scout_delete_is_refused_and_the_scanner_survives(self) -> None:
        scanner = self._create_scanner(name="keep-me")
        self._authenticate_as_scout()

        resp = self.client.delete(f"{self.scanners_url}{scanner.id}/")

        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertTrue(ReplayScanner.objects.filter(pk=scanner.pk).exists())

    @parameterized.expand(
        [
            ("inline", "inline_scan/"),
            ("single", "{scanner_id}/observe/"),
            ("bulk", "{scanner_id}/bulk_observe/"),
            ("retry", "{scanner_id}/observations/{observation_id}/retry/"),
            ("backfill", "{scanner_id}/backfills/"),
            ("resume_backfill", "{scanner_id}/backfills/00000000-0000-0000-0000-000000000001/resume/"),
        ]
    )
    def test_scout_cannot_start_manual_scans(self, _name: str, path: str) -> None:
        scanner = self._create_scanner(name="manual")
        observation = ReplayObservation.objects.create(
            scanner=scanner,
            session_id="session-1",
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
            status=ObservationStatus.FAILED,
            completed_at=timezone.now(),
        )
        self._authenticate_as_scout()

        resp = self.client.post(
            self.scanners_url + path.format(scanner_id=scanner.id, observation_id=observation.id),
            data={},
            format="json",
        )

        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertIn("Scouts cannot start manual scans", resp.json()["detail"])
        observation.refresh_from_db()
        self.assertEqual(observation.status, ObservationStatus.FAILED)

    @parameterized.expand(
        [
            ("uncapped", None, 400, 1000),
            ("capped", 500, 201, 1000),
            ("above_quota", 1001, 400, 1000),
            ("without_quota", 500, 400, None),
        ]
    )
    def test_scout_duplicate_requires_a_credit_limit(
        self, _name: str, credit_limit: int | None, expected_status: int, organization_limit: int | None
    ) -> None:
        self.organization.usage = {
            "replay_vision_credits": {"limit": organization_limit, "free_tier_units": TEST_FREE_CREDITS}
        }
        self.organization.save(update_fields=["usage"])
        scanner = self._create_scanner(name="source", credit_limit=credit_limit)
        self._authenticate_as_scout()

        resp = self.client.post(f"{self.scanners_url}{scanner.id}/duplicate/")

        self.assertEqual(resp.status_code, expected_status, resp.content)
        self.assertEqual(ReplayScanner.objects.filter(team=self.team).count(), 2 if expected_status == 201 else 1)

    def test_scout_cannot_widen_an_enabled_scanner_without_a_credit_limit(self) -> None:
        scanner = self._create_scanner(name="uncapped", enabled=True, credit_limit=None, sampling_rate=0.1)
        self._authenticate_as_scout()

        resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"sampling_rate": 1.0}, format="json")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json()["attr"], "credit_limit")
        scanner.refresh_from_db()
        self.assertEqual(scanner.sampling_rate, 0.1)

    def test_the_person_is_untouched_by_the_scout_rules(self) -> None:
        # The same two calls a scout is refused, from the session the rules must not reach.
        created = self.client.post(self.scanners_url, data=self._payload("uncapped-by-hand"), format="json")
        self.assertEqual(created.status_code, 201, created.json())
        self.assertIsNone(created.json()["credit_limit"])

        deleted = self.client.delete(f"{self.scanners_url}{created.json()['id']}/")

        self.assertEqual(deleted.status_code, 204, deleted.content)


class TestReplayScannerTags(_VisionAPITestCase):
    def _scanner_payload(self, name: str, **extra: Any) -> dict[str, Any]:
        return {
            "name": name,
            "scanner_type": ScannerType.MONITOR,
            "scanner_config": {"prompt": "did checkout complete?"},
            "model": ScannerModel.GEMINI_3_8_FLASH,
            **extra,
        }

    def _tag_names(self, scanner_id: str) -> list[str]:
        return sorted(
            TaggedItem.objects.for_objects(ReplayScanner, [scanner_id]).values_list("tag__name", flat=True),
        )

    @parameterized.expand(
        [
            ("with_tags", ["Checkout ", "funnel"], ["checkout", "funnel"]),
            ("without_tags", None, []),
        ]
    )
    def test_create_persists_tags(self, _name: str, tags: list[str] | None, expected: list[str]) -> None:
        payload = self._scanner_payload("tagged-scanner")
        if tags is not None:
            payload["tags"] = tags
        resp = self.client.post(self.scanners_url, data=payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.json())
        self.assertEqual(sorted(resp.json()["tags"]), expected)
        self.assertEqual(self._tag_names(resp.json()["id"]), expected)

    @parameterized.expand(
        [
            ("replace", ["b", "c"], ["b", "c"]),
            ("clear", [], []),
            ("untouched_when_absent", None, ["a", "b"]),
        ]
    )
    def test_patch_tags(self, _name: str, tags: list[str] | None, expected: list[str]) -> None:
        scanner = self._create_scanner()
        set_tags_on_object(["a", "b"], scanner)
        payload: dict[str, Any] = {"description": "updated"}
        if tags is not None:
            payload["tags"] = tags
        resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data=payload, format="json")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["description"], "updated")
        self.assertEqual(sorted(resp.json()["tags"]), expected)
        self.assertEqual(self._tag_names(str(scanner.id)), expected)

    @parameterized.expand(
        [
            ("comma_in_tag", ["checkout,production"]),
            ("too_many_tags", [f"tag-{i}" for i in range(33)]),
            ("tag_too_long", ["x" * 256]),
        ]
    )
    def test_create_rejects_invalid_tags(self, _name: str, tags: list[str]) -> None:
        resp = self.client.post(self.scanners_url, data=self._scanner_payload("bad-tags", tags=tags), format="json")
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(TaggedItem.objects.count(), 0)

    def test_list_filters_by_tags(self) -> None:
        both = self._create_scanner(name="both-tags")
        set_tags_on_object(["alpha", "beta"], both)
        beta_only = self._create_scanner(name="beta-only")
        set_tags_on_object(["beta"], beta_only)
        self._create_scanner(name="untagged")

        resp = self.client.get(self.scanners_url, {"tags": "alpha"})
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([s["name"] for s in resp.json()["results"]], ["both-tags"])

        # Writes store tagify()d names, so a mixed-case filter value must still match.
        resp = self.client.get(self.scanners_url, {"tags": "Alpha "})
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([s["name"] for s in resp.json()["results"]], ["both-tags"])

        # A scanner matching several requested tags must not appear once per match.
        resp = self.client.get(self.scanners_url, {"tags": "alpha,beta"})
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(sorted(s["name"] for s in resp.json()["results"]), ["beta-only", "both-tags"])

    @parameterized.expand(
        [
            ("changed", ["b"], ["replay_vision_scanner_edited"]),
            ("unchanged", ["a"], []),
            ("unchanged_after_tagify", ["A "], []),
        ]
    )
    def test_tags_only_patch_reports_edit_only_on_change(
        self, _name: str, tags: list[str], expected_events: list[str]
    ) -> None:
        scanner = self._create_scanner()
        set_tags_on_object(["a"], scanner)
        with patch("products.replay_vision.backend.api.scanners.scanner_serializer.report_user_action") as report:
            resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"tags": tags}, format="json")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([call.args[1] for call in report.call_args_list], expected_events)
        if expected_events:
            self.assertEqual(report.call_args.args[2]["edited_fields"], ["tags"])

    def test_create_rolls_back_scanner_when_tag_write_fails(self) -> None:
        with patch("posthog.api.tagged_item.replace_tags_on_object", side_effect=RuntimeError("boom")):
            resp = self.client.post(self.scanners_url, data=self._scanner_payload("atomic", tags=["a"]), format="json")
        self.assertEqual(resp.status_code, 500)
        self.assertFalse(ReplayScanner.objects.filter(team=self.team, name="atomic").exists())

    def test_update_rolls_back_columns_when_tag_write_fails(self) -> None:
        scanner = self._create_scanner(description="before")
        with patch("posthog.api.tagged_item.replace_tags_on_object", side_effect=RuntimeError("boom")):
            resp = self.client.patch(
                f"{self.scanners_url}{scanner.id}/", data={"description": "after", "tags": ["a"]}, format="json"
            )
        self.assertEqual(resp.status_code, 500)
        scanner.refresh_from_db()
        self.assertEqual(scanner.description, "before")

    def test_list_tag_serialization_is_constant_queries(self) -> None:
        first = self._create_scanner(name="scanner-0")
        set_tags_on_object(["alpha"], first)
        self.client.get(self.scanners_url)  # Warm request-scoped caches so both captures compare cleanly.
        with CaptureQueriesContext(connection) as one_row:
            self.assertEqual(self.client.get(self.scanners_url).status_code, 200)
        for i in range(1, 5):
            scanner = self._create_scanner(name=f"scanner-{i}")
            set_tags_on_object(["alpha", f"tag-{i}"], scanner)
        with CaptureQueriesContext(connection) as five_rows:
            self.assertEqual(self.client.get(self.scanners_url).status_code, 200)
        self.assertEqual(len(one_row.captured_queries), len(five_rows.captured_queries))

    def test_list_experiment_access_is_constant_queries(self) -> None:
        first = create_experiment(self.team, "flag-0")
        self._create_scanner(name="scanner-0", experiment_targeting={"experiment_id": first.id})
        self.client.get(self.scanners_url)  # Warm request-scoped caches so both captures compare cleanly.
        with CaptureQueriesContext(connection) as one_row:
            self.assertEqual(self.client.get(self.scanners_url).status_code, 200)
        for i in range(1, 5):
            experiment = create_experiment(self.team, f"flag-{i}")
            self._create_scanner(
                name=f"scanner-{i}",
                scanner_type=ScannerType.EXPERIMENT,
                scanner_config={"prompt": "p", "experiment_id": experiment.id},
            )
        with CaptureQueriesContext(connection) as five_rows:
            self.assertEqual(self.client.get(self.scanners_url).status_code, 200)
        self.assertEqual(len(one_row.captured_queries), len(five_rows.captured_queries))


class TestScannerDuplicateAction(_VisionAPITestCase):
    def _duplicate(self, scanner_id: Any) -> Any:
        return self.client.post(f"{self.scanners_url}{scanner_id}/duplicate/")

    def test_duplicate_copies_stored_fields_the_read_path_redacts(self) -> None:
        experiment = create_experiment(self.team, "checkout-redesign")
        targeting = {"experiment_id": experiment.id, "variant_keys": ["test"], "use_exposure_fallback": False}
        # A stored filter that no longer passes RecordingsQuery validation: the serializer's read
        # path nulls it, so a copy built from the list response would silently lose it.
        stale_query = {"kind": "RecordingsQuery", "duration": "not-a-list"}
        source = self._create_scanner(
            name="redacted-source",
            query=stale_query,
            experiment_targeting=targeting,
            credit_limit=500,
            sampling_rate=0.25,
            enabled=True,
        )
        set_tags_on_object(["checkout", "billing"], source)

        resp = self._duplicate(source.id)

        self.assertEqual(resp.status_code, 201, resp.json())
        body = resp.json()
        self.assertEqual(body["name"], "redacted-source (copy)")
        self.assertFalse(body["enabled"])
        # The response still goes through the read path, which redacts the invalid stored filter.
        self.assertIsNone(body["query"])
        copy = ReplayScanner.objects.get(id=body["id"])
        self.assertEqual(copy.query, stale_query)
        self.assertEqual(copy.experiment_targeting, targeting)
        self.assertEqual(copy.credit_limit, 500)
        self.assertEqual(copy.sampling_rate, 0.25)
        self.assertEqual(copy.scanner_config, source.scanner_config)
        self.assertFalse(copy.enabled)
        self.assertEqual(copy.created_by_id, self.user.id)
        self.assertEqual(sorted(copy.tagged_items.values_list("tag__name", flat=True)), ["billing", "checkout"])

    def test_duplicate_drops_targeting_for_an_experiment_the_caller_cannot_view(self) -> None:
        experiment = create_experiment(self.team, "pricing-test")
        targeting = {"experiment_id": experiment.id, "variant_keys": ["test"], "use_exposure_fallback": False}
        source = self._create_scanner(name="targeted-source", experiment_targeting=targeting)

        # A scanner is viewable at a coarser grain than its experiment, so this caller reads the
        # scanner with the targeting already nulled. Copying the stored row instead would hand them
        # a scanner that scans against an experiment the create path refuses to target.
        with patch(
            "products.replay_vision.backend.api.scanners.viewset.is_experiment_accessible",
            return_value=False,
        ):
            resp = self._duplicate(source.id)

        self.assertEqual(resp.status_code, 201, resp.json())
        copy = ReplayScanner.objects.get(id=resp.json()["id"])
        self.assertIsNone(copy.experiment_targeting)
        source.refresh_from_db()
        self.assertEqual(source.experiment_targeting, targeting)

    def test_duplicate_numbers_the_copy_name_when_taken(self) -> None:
        source = self._create_scanner(name="my-scanner")
        first = self._duplicate(source.id)
        second = self._duplicate(source.id)
        self.assertEqual(first.status_code, 201, first.json())
        self.assertEqual(second.status_code, 201, second.json())
        self.assertEqual(first.json()["name"], "my-scanner (copy)")
        self.assertEqual(second.json()["name"], "my-scanner (copy 2)")

    def test_duplicate_rejected_without_resource_level_editor_access(self) -> None:
        source = self._create_scanner(name="my-scanner")
        # A caller holding an object-level editor grant while the resource level is "none":
        # the permission class admits the request, so the action must enforce the
        # resource-level bar itself, exactly as the create action does.
        with (
            patch(
                "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource",
                side_effect=lambda resource, **_: resource != "replay_scanner",
            ),
            patch(
                "products.access_control.backend.facade.user_access_control.UserAccessControl.has_any_specific_access_for_resource",
                return_value=True,
            ),
        ):
            resp = self._duplicate(source.id)
        self.assertEqual(resp.status_code, 403, resp.json())
        self.assertIn("editor access", resp.json()["detail"])
        self.assertEqual(ReplayScanner.objects.filter(team=self.team).count(), 1)

    def test_duplicate_reports_a_distinct_event(self) -> None:
        source = self._create_scanner(name="my-scanner")
        with patch("products.replay_vision.backend.api.scanners.viewset.report_user_action") as report:
            resp = self._duplicate(source.id)
        self.assertEqual(resp.status_code, 201, resp.json())
        copy_id = resp.json()["id"]
        report.assert_called_once()
        self.assertEqual(report.call_args.args[1], "replay_vision_scanner_duplicated")
        properties = report.call_args.args[2]
        self.assertEqual(properties["scanner_id"], copy_id)
        self.assertEqual(properties["source_scanner_id"], str(source.id))
        self.assertEqual(properties["scanner_type"], ScannerType.MONITOR)


class TestScannerSignalSourceEnablement(_VisionAPITestCase):
    def _payload(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": "signal-enablement",
            "scanner_type": ScannerType.MONITOR,
            "scanner_config": {"prompt": "p"},
            "model": ScannerModel.GEMINI_3_8_FLASH,
        }
        payload.update(overrides)
        return payload

    def _has_source_config(self) -> bool:
        return SignalSourceConfig.objects.filter(team=self.team, source_product="replay_vision").exists()

    def test_creating_with_emits_signals_writes_no_source_config(self) -> None:
        # Scanner findings are self-authorizing — the scanner is the config, so no SignalSourceConfig row is created.
        resp = self.client.post(self.scanners_url, data=self._payload(emits_signals=True), format="json")
        self.assertEqual(resp.status_code, 201, resp.json())
        assert not self._has_source_config()

    def test_enabling_emits_signals_on_update_writes_no_source_config(self) -> None:
        scanner = self._create_scanner()
        resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"emits_signals": True}, format="json")
        self.assertEqual(resp.status_code, 200, resp.json())
        assert not self._has_source_config()


class TestScannerSelfDrivingStatsAPI(_VisionAPITestCase):
    def test_returns_the_scanners_signal_outcomes(self) -> None:
        # Wiring guard: the endpoint must query the signals facade for this scanner's slice and
        # serialize the outcome counts; a dropped extra filter would return team-wide numbers.
        scanner = self._create_scanner()
        created_at = datetime(2026, 5, 1, tzinfo=UTC)
        outcomes = SignalSourceSliceOutcomes(
            signal_count=5,
            report_count=2,
            pr_count=1,
            merged_pr_count=1,
            reports=[
                SignalSourceSliceReport(id="r-new", title="Checkout stalls", status="ready", created_at=created_at),
                SignalSourceSliceReport(id="r-old", title=None, status="potential", created_at=created_at),
            ],
            pull_requests=[SignalSourceSlicePullRequest(url="https://github.com/example/app/pull/1", merged=True)],
        )
        with patch(
            "products.replay_vision.backend.api.scanners.viewset.get_outcomes_for_signal_source_slice",
            return_value=outcomes,
        ) as mock_outcomes:
            response = self.client.get(f"{self.scanners_url}{scanner.id}/self_driving_stats/")

        assert response.status_code == 200
        assert response.json() == {
            "signals_emitted": 5,
            "reports_contributed": 2,
            "prs_opened": 1,
            "prs_merged": 1,
            "reports": [
                {"id": "r-new", "title": "Checkout stalls", "status": "ready"},
                {"id": "r-old", "title": None, "status": "potential"},
            ],
            "pull_requests": [{"url": "https://github.com/example/app/pull/1", "merged": True}],
        }
        kwargs = mock_outcomes.call_args.kwargs
        assert kwargs["source_product"] == "replay_vision"
        assert kwargs["source_type"] == "scanner_finding"
        assert kwargs["extra_equals"] == {"scanner_id": str(scanner.id)}

    def test_denied_without_inbox_read_access(self) -> None:
        # Scopes only gate API keys, so a session member denied inbox access must not read the
        # report titles and PR links this response carries.
        scanner = self._create_scanner()
        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource",
            side_effect=lambda resource, required_level=None, **_: resource != "task",
        ):
            response = self.client.get(f"{self.scanners_url}{scanner.id}/self_driving_stats/")

        assert response.status_code == 403, response.json()


class TestScannerActivityLogging(_VisionAPITestCase):
    def _logs(self, scanner_id: str) -> list[ActivityLog]:
        return list(
            ActivityLog.objects.filter(team_id=self.team.id, scope="ReplayScanner", item_id=str(scanner_id)).order_by(
                "created_at"
            )
        )

    def test_api_crud_is_audited(self) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "checkout-monitor",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "did the user check out?"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.json())
        scanner_id = resp.json()["id"]

        self.client.patch(
            f"{self.scanners_url}{scanner_id}/",
            data={"scanner_config": {"prompt": "did the user abandon the cart?"}},
            format="json",
        )
        self.client.delete(f"{self.scanners_url}{scanner_id}/")

        logs = self._logs(scanner_id)
        self.assertEqual([log.activity for log in logs], ["created", "updated", "deleted"])
        self.assertEqual(logs[0].user, self.user)

        detail = cast(dict[str, Any], logs[1].detail)
        changed_fields = {change["field"] for change in detail["changes"]}
        self.assertEqual(changed_fields, {"scanner_config"})

    def test_machine_owned_writes_are_not_audited(self) -> None:
        scanner = self._create_scanner()
        ActivityLog.objects.all().delete()

        scanner.admission_credits_since_refresh = 7
        scanner.save(update_fields=["admission_credits_since_refresh"])

        self.assertEqual(self._logs(str(scanner.id)), [])

    def test_inline_scanners_are_not_audited(self) -> None:
        scanner = self._create_scanner(name="", origin=ScannerOrigin.INLINE, inline_key="fingerprint")

        self.assertEqual(self._logs(str(scanner.id)), [])

    @time_machine.travel(FROZEN_TIME, tick=False)
    def test_the_audit_diff_does_not_read_a_scanner_s_observations(self) -> None:
        # changes_between walks reverse relations and reads each one in full, so an unexcluded
        # `observations` would scan the whole table on every edit, under the save's row lock.
        scanner = self._create_scanner()
        ReplayObservation.objects.create(
            scanner=scanner,
            team=self.team,
            session_id="sess-audit-diff",
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        previous = ReplayScanner.objects.get(pk=scanner.pk)
        current = ReplayScanner.objects.get(pk=scanner.pk)
        current.scanner_config = {"prompt": "did the user abandon the cart?"}

        with CaptureQueriesContext(connection) as queries:
            changes = changes_between("ReplayScanner", previous=previous, current=current)

        self.assertEqual({change.field for change in changes}, {"scanner_config"})
        observation_reads = [q for q in queries.captured_queries if "replay_vision_replayobservation" in q["sql"]]
        self.assertEqual(observation_reads, [])

    def test_every_machine_owned_field_is_excluded(self) -> None:
        # A machine-written column that misses the registry turns every sweep into an audit row.
        self.assertEqual(set(ReplayScanner._MACHINE_OWNED_FIELDS) - set(replay_scanner_machine_fields), set())
