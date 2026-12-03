from datetime import UTC, datetime, timedelta
from typing import Any

import time_machine
from posthog.test.base import ClickhouseTestMixin
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.models import Organization, PersonalAPIKey, Team, User
from posthog.models.utils import generate_random_token_personal, hash_key_value, uuid7

from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.models.cohort import Cohort
from products.replay_vision.backend.api.scanners.scanner_serializer import ReplayScannerSerializer
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_usage import ReplayObservationUsage
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerType
from products.replay_vision.backend.models.replay_scanner_backfill import ReplayScannerBackfill
from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.queries import ESTIMATE_STALE_AFTER, SAVE_ESTIMATE_BUDGET
from products.replay_vision.backend.queries.scanner_volume_estimate import estimate_scanner_session_volume
from products.replay_vision.backend.quota import BillingPeriod, _current_period_bounds
from products.replay_vision.backend.temporal.constants import SWEEP_READ_BUDGET_BYTES_24H
from products.replay_vision.backend.tests.helpers import (
    FROZEN_TIME,
    _VisionAPITestCase,
    create_experiment,
    make_scanner,
    mark_edited_and_swept,
    snapshot_for as _snapshot_for,
)
from products.session_replay.backend.queries.test.session_replay_sql import produce_replay_summary

RECENT_RECORDINGS_PROBE = "products.replay_vision.backend.api.scanners.scanner_serializer.has_recent_recordings"


@frozen
class _MonthSpend:
    credits: int
    observations: int


@time_machine.travel(FROZEN_TIME, tick=False)
class TestScannerEstimatePersistence(_VisionAPITestCase):
    def _create_payload(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": "estimate-persistence",
            "scanner_type": ScannerType.MONITOR,
            "scanner_config": {"prompt": "p"},
            "model": ScannerModel.GEMINI_3_8_FLASH,
        }
        payload.update(overrides)
        return payload

    def test_create_refreshes_estimate(self) -> None:
        resp = self.client.post(self.scanners_url, data=self._create_payload(), format="json")
        self.assertEqual(resp.status_code, 201, resp.json())
        self.mock_refresh_estimate.assert_called_once()
        self.assertEqual(str(self.mock_refresh_estimate.call_args.args[0].id), resp.json()["id"])
        # A save blocks the request, so it takes the tighter clock, and it persists the number, so it
        # keeps the full week.
        self.assertEqual(self.mock_refresh_estimate.call_args.kwargs["budget"], SAVE_ESTIMATE_BUDGET)

    def test_create_succeeds_when_estimate_refresh_fails(self) -> None:
        self.mock_refresh_estimate.side_effect = RuntimeError("clickhouse down")
        resp = self.client.post(self.scanners_url, data=self._create_payload(), format="json")
        self.assertEqual(resp.status_code, 201, resp.json())
        self.assertIsNone(resp.json()["estimated_monthly_observations"])

    def test_response_exposes_estimated_monthly_observations(self) -> None:
        scanner = self._create_scanner()
        estimated_at = timezone.now()
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            estimated_monthly_observations=42, estimated_at=estimated_at
        )
        body = self.client.get(f"{self.scanners_url}{scanner.id}/").json()
        self.assertEqual(body["estimated_monthly_observations"], 42)
        self.assertEqual(body["estimated_at"], estimated_at.isoformat().replace("+00:00", "Z"))

    @parameterized.expand(
        [
            ("no_limit", None, None),
            ("limit_above_projection", 10_000, None),
            ("limit_below_projection", 100, 100),
        ]
    )
    def test_estimated_monthly_credits_clamp_to_the_scanner_credit_limit(
        self, _name: str, credit_limit: int | None, clamped_to: int | None
    ) -> None:
        scanner = self._create_scanner()
        ReplayScanner.objects.filter(pk=scanner.pk).update(credit_limit=credit_limit)
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            estimated_monthly_observations=42, estimated_at=timezone.now()
        )
        body = self.client.get(f"{self.scanners_url}{scanner.id}/").json()
        expected = clamped_to if clamped_to is not None else 42 * observation_credits_for_model(scanner.model)
        self.assertEqual(body["estimated_monthly_credits"], expected)

    @parameterized.expand(
        [
            ("sampling_rate_change", {"sampling_rate": 0.5}, True),
            ("query_change", {"query": {"kind": "RecordingsQuery", "operand": "AND"}}, True),
            ("rename_only", {"name": "renamed"}, False),
            ("sampling_rate_unchanged", {"sampling_rate": 1.0}, False),
            ("disable", {"enabled": False}, False),
        ]
    )
    def test_update_refreshes_only_on_volume_affecting_changes(
        self, _name: str, body: dict[str, Any], expect_refresh: bool
    ) -> None:
        scanner = self._create_scanner(sampling_rate=1.0)
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            estimated_monthly_observations=10, estimated_at=timezone.now()
        )
        self.mock_refresh_estimate.reset_mock()

        resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data=body, format="json")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(self.mock_refresh_estimate.called, expect_refresh)

    @parameterized.expand(
        [
            ("fresh_estimate_skips_inline_refresh", ESTIMATE_STALE_AFTER - timedelta(hours=1), False),
            ("stale_estimate_refreshes_inline", ESTIMATE_STALE_AFTER + timedelta(hours=1), True),
        ]
    )
    def test_reenabling_refreshes_inline_only_when_stale(
        self, _name: str, estimate_age: timedelta, expect_refresh: bool
    ) -> None:
        scanner = self._create_scanner(enabled=False)
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            estimated_monthly_observations=10, estimated_at=timezone.now() - estimate_age
        )
        self.mock_refresh_estimate.reset_mock()

        resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"enabled": True}, format="json")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(self.mock_refresh_estimate.called, expect_refresh)

    def test_update_backfills_a_never_computed_estimate(self) -> None:
        scanner = self._create_scanner()
        self.mock_refresh_estimate.reset_mock()

        resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"name": "renamed"}, format="json")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.mock_refresh_estimate.assert_called_once()


class TestReplayScannerEstimateAction(ClickhouseTestMixin, _VisionAPITestCase):
    @property
    def estimate_url(self) -> str:
        return f"{self.scanners_url}estimate/"

    def _ingest_session(self, *, days_ago: float) -> None:
        # HogQL skips non-UUIDv7 `$session_id` values, so the estimate query would return 0 for them.
        first_timestamp = timezone.now() - timedelta(days=days_ago)
        produce_replay_summary(
            team_id=self.team.pk,
            session_id=str(uuid7()),
            distinct_id="estimate-distinct-id",
            first_timestamp=first_timestamp,
            last_timestamp=first_timestamp + timedelta(minutes=5),
            # Clear the scanner eligibility bounds the estimate applies, so these sessions count.
            active_milliseconds=30_000,
        )

    @parameterized.expand(
        [
            ("sampling_rate_above_one", {"sampling_rate": 1.5}),
            ("sampling_rate_negative", {"sampling_rate": -0.1}),
            (
                "both_scope_shapes",
                {"experiment": {"experiment_id": 1}, "experiment_targeting": {"experiment_id": 1, "variant": None}},
            ),
            ("empty_variant_list", {"experiment": {"experiment_id": 1, "variants": []}}),
            # The estimate takes the same filter a saved scanner keeps, so it applies the same rules.
            ("query_oversized", {"query": {"distinct_ids": ["x" * 1_000 for _ in range(100)]}}),
            ("query_experiment_exposure", {"query": {"experiment_exposure": {"experiment_id": 1}}}),
            ("query_not_an_object", {"query": ["kind", "RecordingsQuery"]}),
            ("query_missing_cohort", {"query": {"properties": [{"type": "cohort", "key": "id", "value": 999999}]}}),
            ("query_malformed_entity", {"query": {"events": [{"id": "$pageview", "properties": 1}]}}),
        ]
    )
    def test_estimate_rejects_invalid_input(self, _name: str, payload: dict[str, Any]) -> None:
        resp = self.client.post(self.estimate_url, data=payload, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_an_action_the_caller_cannot_read_is_refused_inside_hogql(self) -> None:
        # The HogQL action resolver loads any action in the project, so the object-level check has to
        # reach the ids an expression names, or a member could count a restricted action's sessions.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        action = create_action(team=self.team, name="Restricted", created_by=self.user)
        AccessControl.objects.create(team=self.team, resource="action", resource_id=str(action.id), access_level="none")
        member = User.objects.create_and_join(self.organization, "member@example.com", "testtest")
        self.client.force_login(member)
        query = {"kind": "RecordingsQuery", "properties": [{"type": "hogql", "key": f"matchesAction({action.id})"}]}

        resp = self.client.post(self.estimate_url, data={"query": query}, format="json")

        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(
            resp.json()["detail"], f"This recording filter uses action {action.id}, which this project doesn't have."
        )

    @parameterized.expand(
        [
            ("estimate", "cohort", "This recording filter uses cohorts, which your access doesn't cover."),
            ("create", "cohort", "This recording filter uses cohorts, which your access doesn't cover."),
            ("estimate", "hogql", "This recording filter uses cohorts, which your access doesn't cover."),
        ]
    )
    def test_a_token_without_cohort_read_cannot_filter_by_cohort(self, endpoint: str, form: str, detail: str) -> None:
        cohort = Cohort.objects.create(team=self.team, name="Paying customers")
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="cohort-scope-test",
            user=self.user,
            secure_value=hash_key_value(key),
            scopes=["replay_scanner:write", "session_recording:read"],
        )
        cohort_filter = (
            {"type": "cohort", "key": "id", "value": cohort.id}
            if form == "cohort"
            else {"type": "hogql", "key": f"person_id IN COHORT {cohort.id}"}
        )
        query = {"kind": "RecordingsQuery", "properties": [cohort_filter]}
        url, data = (
            (self.estimate_url, {"query": query})
            if endpoint == "estimate"
            else (
                self.scanners_url,
                {
                    "name": "cohort-scoped",
                    "scanner_type": ScannerType.MONITOR,
                    "scanner_config": {"prompt": "p"},
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                    "query": query,
                },
            )
        )

        resp = self.client.post(url, data=data, format="json", HTTP_AUTHORIZATION=f"Bearer {key}")

        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["detail"], detail)

    def test_estimate_scopes_to_an_experiment_scanners_experiment(self) -> None:
        # An experiment scanner keeps its experiment in its config, so the estimate has to take that
        # shape, or an agent sizing one counts every session instead of the exposed ones.
        experiment = create_experiment(self.team, "estimate-flag", launched=True, variants=["control", "test"])
        scope = {"experiment_id": experiment.id, "variants": ["test"]}
        with patch(
            "products.replay_vision.backend.api.scanners.viewset.estimate_scanner_session_volume",
            wraps=estimate_scanner_session_volume,
        ) as estimate:
            resp = self.client.post(self.estimate_url, data={"experiment": scope}, format="json")
        self.assertEqual(resp.status_code, 200, resp.json())
        exposure = estimate.call_args.kwargs["query"].experiment_exposure
        self.assertEqual((exposure.experiment_id, exposure.variants), (experiment.id, ["test"]))

        # A denied or unknown experiment reads the same, so its existence can't be probed.
        resp = self.client.post(self.estimate_url, data={"experiment": {"experiment_id": 999_999}}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["attr"], "experiment")

    def test_estimate_counts_only_in_window_sessions(self) -> None:
        for index in range(3):
            self._ingest_session(days_ago=index + 1)
        # Inside the earliest probe but outside the 7-day scan window, clamping window_days to a deterministic 7.
        self._ingest_session(days_ago=7)

        resp = self.client.post(self.estimate_url, data={}, format="json")
        self.assertEqual(resp.status_code, 200)

        body = resp.json()
        self.assertEqual(body["matched_sessions_in_window"], 3)
        self.assertEqual(body["window_days"], 7)
        self.assertEqual(body["estimated_observations_per_month"], round(3 / 7 * 30))
        # Defaults to gemini-3-flash-preview (5 credits) when the request names no model.
        self.assertEqual(body["credits_per_observation"], 5)
        self.assertEqual(body["estimated_credits_per_month"], round(3 / 7 * 30) * 5)

    def test_estimate_prices_credits_at_proposed_model(self) -> None:
        for index in range(3):
            self._ingest_session(days_ago=index + 1)
        self._ingest_session(days_ago=40)

        resp = self.client.post(self.estimate_url, data={"model": "gemini-3.5-flash-lite"}, format="json")
        self.assertEqual(resp.status_code, 200)

        body = resp.json()
        self.assertEqual(body["credits_per_observation"], 2)
        self.assertEqual(body["estimated_credits_per_month"], body["estimated_observations_per_month"] * 2)

    def test_estimate_applies_sampling(self) -> None:
        for index in range(4):
            self._ingest_session(days_ago=index + 1)
        # Inside the earliest probe but outside the 7-day scan window, clamping window_days to a deterministic 7.
        self._ingest_session(days_ago=7)

        resp = self.client.post(self.estimate_url, data={"sampling_rate": 0.5}, format="json")
        self.assertEqual(resp.status_code, 200)

        body = resp.json()
        self.assertEqual(body["matched_sessions_in_window"], 4)
        self.assertEqual(body["window_days"], 7)
        self.assertEqual(body["sampling_rate"], 0.5)
        self.assertEqual(body["estimated_observations_per_month"], round(4 / 7 * 30 * 0.5))

    def test_estimate_others_sum_is_enabled_only_and_excludes_the_edited_scanner(self) -> None:
        self._ingest_session(days_ago=1)

        def make(name: str, *, enabled: bool, estimate: int) -> ReplayScanner:
            return make_scanner(self.team, name=name, enabled=enabled, estimated_monthly_observations=estimate)

        a = make("a", enabled=True, estimate=100)
        make("b", enabled=True, estimate=250)
        make("disabled", enabled=False, estimate=999)  # disabled scanners don't count

        # New scanner (no scanner_id): others = both enabled scanners, credit-weighted at 15/observation.
        new_body = self.client.post(self.estimate_url, data={}, format="json").json()
        self.assertEqual(new_body["other_enabled_scanners_monthly_credits"], 350 * 15)

        # Editing scanner `a`: its own stored estimate is excluded so the forecast won't double-count it.
        edit_body = self.client.post(self.estimate_url, data={"scanner_id": str(a.id)}, format="json").json()
        self.assertEqual(edit_body["other_enabled_scanners_monthly_credits"], 250 * 15)

    @time_machine.travel(FROZEN_TIME, tick=False)
    def test_estimate_reports_active_backfill_commitment(self) -> None:
        # The editor replaces the fleet total with `others + this scanner`, which drops the backfill credits the
        # quota snapshot carries. Without this field the forecast understates period-end spend while one runs.
        scanner = ReplayScanner.objects.create(
            team=self.team,
            name="backfilled",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        ReplayScannerBackfill.objects.for_team(self.team.id).create(
            scanner=scanner,
            team=self.team,
            window_start=timezone.now() - timedelta(days=5),
            window_end=timezone.now(),
            scanner_snapshot={},
            credits_per_observation=5,
            total_count=100,
            dispatched_count=40,
        )

        body = self.client.post(self.estimate_url, data={}, format="json").json()

        assert body["active_backfill_credits"] == 60 * 5

    def test_estimate_reports_no_backfill_commitment_when_none_are_active(self) -> None:
        body = self.client.post(self.estimate_url, data={}, format="json").json()
        assert body["active_backfill_credits"] == 0

    def test_estimate_rejects_scanner_id_outside_the_request_team(self) -> None:
        # A scanner_id from another team (even same org) must be rejected, not silently excluded from the others-sum.
        other_team = Team.objects.create(organization=self.team.organization, name="sibling")
        other_scanner = make_scanner(
            other_team,
            name="theirs",
            enabled=True,
            estimated_monthly_observations=500,
        )
        resp = self.client.post(self.estimate_url, data={"scanner_id": str(other_scanner.id)}, format="json")
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "scanner_id")


@time_machine.travel(FROZEN_TIME, tick=False)
class TestScannerSpend(_VisionAPITestCase):
    def _succeeded_observation(
        self, scanner: ReplayScanner, session_id: str, created_at=None, credits: int | None = None
    ) -> ReplayObservation:
        observation = ReplayObservation.objects.create(
            scanner=scanner,
            session_id=session_id,
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
        )
        if created_at is not None:
            ReplayObservation.objects.filter(pk=observation.pk).update(created_at=created_at)
            observation.refresh_from_db()
        ReplayObservationUsage.objects.create(
            observation_id=observation.id,
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
            scanner_id=scanner.id,
            observation_created_at=observation.created_at,
            model=scanner.model,
            credits=observation_credits_for_model(scanner.model) if credits is None else credits,
        )
        return observation

    def _spend_by_name(self, response_json: dict) -> dict[str, _MonthSpend]:
        return {
            row["name"]: _MonthSpend(credits=row["credits_this_month"], observations=row["observations_this_month"])
            for row in response_json["results"]
        }

    def test_spend_sums_current_period_receipts(self) -> None:
        spender = self._create_scanner(name="spender")
        self._create_scanner(name="idle")
        cost = observation_credits_for_model(spender.model)
        self._succeeded_observation(spender, "in-window")
        self._succeeded_observation(spender, "repriced", credits=cost + 7)
        self._succeeded_observation(spender, "deleted").delete()
        ReplayObservation.objects.create(
            scanner=spender,
            session_id="failed-in-window",
            scanner_snapshot=_snapshot_for(spender),
            triggered_by=ObservationTrigger.SCHEDULE,
            status=ObservationStatus.FAILED,
            completed_at=timezone.now(),
        )
        self._succeeded_observation(spender, "last-period", created_at=timezone.now() - timedelta(days=45))

        resp = self.client.get(self.scanners_url)
        self.assertEqual(resp.status_code, 200, resp.json())
        spend = self._spend_by_name(resp.json())
        self.assertEqual(spend["spender"], _MonthSpend(credits=3 * cost + 7, observations=3))
        self.assertEqual(spend["idle"], _MonthSpend(credits=0, observations=0))

    def test_order_by_credits_matches_displayed_values(self) -> None:
        low = self._create_scanner(name="low")
        high = self._create_scanner(name="high")
        self._succeeded_observation(low, "low-1")
        for i in range(3):
            self._succeeded_observation(high, f"high-{i}")

        resp = self.client.get(f"{self.scanners_url}?order_by=-credits_this_month")
        self.assertEqual(resp.status_code, 200, resp.json())
        rows = resp.json()["results"]
        displayed = [row["credits_this_month"] for row in rows]
        self.assertEqual(displayed, sorted(displayed, reverse=True))
        self.assertEqual([row["name"] for row in rows[:2]], ["high", "low"])

    def test_limit_reached_is_reported_per_scanner(self) -> None:
        scanner = self._create_scanner()
        cost = observation_credits_for_model(scanner.model)
        ReplayScanner.objects.filter(pk=scanner.pk).update(credit_limit=cost)

        resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertIs(resp.json()["limit_reached"], False)

        self._succeeded_observation(scanner, "over-limit")

        resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertIs(resp.json()["limit_reached"], True)
        self.assertEqual(resp.json()["credits_used_against_limit"], cost)

    def test_sweep_throttle_factor_follows_the_frequent_sweeps_reads_and_the_override(self) -> None:
        scanner = self._create_scanner()
        hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0).isoformat()
        # Deep-pass reads have their own budget, so they must not slow the sweep the status reports.
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            fast_read_bytes_by_hour={hour: 3 * SWEEP_READ_BUDGET_BYTES_24H},
            deep_read_bytes_by_hour={hour: 100 * SWEEP_READ_BUDGET_BYTES_24H},
        )
        self.assertEqual(self.client.get(f"{self.scanners_url}{scanner.id}/").json()["sweep_throttle_factor"], 3)

        ReplayScanner.objects.filter(pk=scanner.pk).update(sweep_throttle_factor_override=1)
        self.assertEqual(self.client.get(f"{self.scanners_url}{scanner.id}/").json()["sweep_throttle_factor"], 1)

    def test_limit_fields_are_per_row_on_the_list_endpoint(self) -> None:
        # The page's budgets are computed once and cached on the shared serializer context, so a lookup
        # keyed on the wrong scanner would give every row the first row's answer.
        capped = self._create_scanner(name="capped")
        self._create_scanner(name="uncapped")
        free = self._create_scanner(name="free")
        cost = observation_credits_for_model(capped.model)
        ReplayScanner.objects.filter(pk=capped.pk).update(credit_limit=cost)
        ReplayScanner.objects.filter(pk=free.pk).update(free_only=True)
        self._succeeded_observation(capped, "capped-spend")

        with patch(RECENT_RECORDINGS_PROBE) as recent_recordings_probe:
            resp = self.client.get(self.scanners_url)
        self.assertEqual(resp.status_code, 200, resp.json())
        recent_recordings_probe.assert_not_called()
        by_name = {row["name"]: row for row in resp.json()["results"]}
        self.assertIs(by_name["capped"]["limit_reached"], True)
        self.assertIs(by_name["uncapped"]["limit_reached"], False)
        self.assertEqual(by_name["capped"]["credits_used_against_limit"], cost)
        self.assertEqual(by_name["uncapped"]["credits_used_against_limit"], 0)
        self.assertEqual(
            {name: row["limit_from_free_credits"] for name, row in by_name.items()},
            {"capped": False, "uncapped": False, "free": True},
        )
        # Replay is off for the test team, which outranks every scanner's own status.
        self.assertEqual({row["status"] for row in by_name.values()}, {"replay_off"})

        self.team.session_recording_opt_in = True
        self.team.save()
        with patch(RECENT_RECORDINGS_PROBE, return_value=True):
            by_name = {row["name"]: row for row in self.client.get(self.scanners_url).json()["results"]}
        self.assertEqual(
            {name: (row["status"], row["status_reason"]) for name, row in by_name.items()},
            {"capped": ("limit_reached", "credit_limit"), "uncapped": ("starting", None), "free": ("starting", None)},
        )

    @parameterized.expand(
        [
            ("never matched", False, None, "never_matched"),
            ("matched before the last change", True, None, "no_matches_since_change"),
            ("an old-version backfill still running after the edit", True, 1, "no_matches_since_change"),
            ("a non-integer snapshot version after the edit", True, "2.0", "no_matches_since_change"),
        ]
    )
    def test_a_scanner_that_matched_nothing_for_a_day_reports_no_matches(
        self, _name: str, matched_before: bool, version_after_edit: int | str | None, reason: str
    ) -> None:
        self.team.session_recording_opt_in = True
        self.team.save()
        scanner = self._create_scanner(name="quiet")
        quiet = self._create_scanner(name="matching")
        edited = mark_edited_and_swept(scanner, quiet)
        if matched_before:
            self._succeeded_observation(scanner, "before-edit", created_at=edited - timedelta(hours=1))
        if version_after_edit is not None:
            after_edit = self._succeeded_observation(scanner, "old-backfill", created_at=edited + timedelta(hours=1))
            ReplayObservation.objects.filter(pk=after_edit.pk).update(
                scanner_snapshot={**after_edit.scanner_snapshot, "scanner_version": version_after_edit}
            )
        self._succeeded_observation(quiet, "after-edit", created_at=edited + timedelta(hours=1))
        # Every observation so far snapshots version 1, so the edit to version 2 leaves the quiet scanner unmatched.
        ReplayScanner.all_origins.filter(pk=scanner.pk).update(scanner_version=2)

        with patch(RECENT_RECORDINGS_PROBE, return_value=True):
            by_name = {row["name"]: row for row in self.client.get(self.scanners_url).json()["results"]}

        self.assertEqual((by_name["quiet"]["status"], by_name["quiet"]["status_reason"]), ("no_matches", reason))
        self.assertEqual(by_name["matching"]["status"], "running")

    def test_a_never_edited_scanner_that_matched_nothing_reports_never_matched(self) -> None:
        self.team.session_recording_opt_in = True
        self.team.save()
        scanner = self._create_scanner(name="quiet")
        mark_edited_and_swept(scanner)
        ReplayScanner.all_origins.filter(pk=scanner.pk).update(version_changed_at=None)

        with patch(RECENT_RECORDINGS_PROBE, return_value=True):
            row = self.client.get(self.scanners_url).json()["results"][0]

        self.assertEqual((row["status"], row["status_reason"]), ("no_matches", "never_matched"))

    def test_an_edited_scanner_with_no_version_change_date_is_never_checked_for_matches(self) -> None:
        self.team.session_recording_opt_in = True
        self.team.save()
        scanner = self._create_scanner(name="quiet")
        mark_edited_and_swept(scanner)
        ReplayScanner.all_origins.filter(pk=scanner.pk).update(version_changed_at=None, scanner_version=2)

        with patch(RECENT_RECORDINGS_PROBE, return_value=True), CaptureQueriesContext(connection) as queries:
            row = self.client.get(self.scanners_url).json()["results"][0]

        self.assertEqual((row["status"], row["status_reason"]), ("running", None))
        self.assertFalse([q for q in queries if "jsonb_typeof" in q["sql"]])

    @parameterized.expand(
        [
            (f"{state} for {caller}", opt_in, recent, status, caller)
            for state, opt_in, recent, status in [
                ("replay off", False, True, "replay_off"),
                ("no recent recordings", True, False, "no_recordings"),
                ("no matches", True, True, "no_matches"),
            ]
            for caller in ("member denied recordings", "key without the recordings scope")
        ]
    )
    def test_a_caller_who_cannot_read_recordings_learns_nothing_about_them(
        self, _name: str, opt_in: bool, recent: bool, status: str, caller: str
    ) -> None:
        self.team.session_recording_opt_in = opt_in
        self.team.save()
        mark_edited_and_swept(self._create_scanner(name="quiet"))
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="scanner-read-only", user=self.user, secure_value=hash_key_value(key), scopes=["replay_scanner:read"]
        )

        with patch(RECENT_RECORDINGS_PROBE, return_value=recent):
            self.assertEqual(self.client.get(self.scanners_url).json()["results"][0]["status"], status)
            if caller == "member denied recordings":
                AccessControl.objects.create(
                    team=self.team, resource="session_recording", resource_id=None, access_level="none"
                )
                resp = self.client.get(self.scanners_url)
            else:
                # The key's owner can read recordings, so only the key's own scopes deny it.
                resp = self.client.get(self.scanners_url, HTTP_AUTHORIZATION=f"Bearer {key}")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["results"][0]["status"], "running")

    def test_limit_below_one_observation_reports_reached_before_any_spend(self) -> None:
        # `limit_reached` answers "can this scanner run again", not "has it spent its limit". A cap
        # smaller than one observation blocks the scanner immediately, and the UI must say so.
        scanner = self._create_scanner()
        ReplayScanner.objects.filter(pk=scanner.pk).update(
            credit_limit=observation_credits_for_model(scanner.model) - 1
        )

        resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertIs(resp.json()["limit_reached"], True)
        self.assertEqual(resp.json()["credits_used_against_limit"], 0)

    def test_list_endpoint_query_count_does_not_scale_with_page_size(self) -> None:
        # Both spend figures are computed once per page and cached on the shared serializer context.
        # Asserting the count rather than matching SQL text keeps this from breaking on a query refactor
        # that preserves the property, and from passing on an N+1 that happens to be shaped differently.
        def settled_scanner(name: str) -> ReplayScanner:
            # Old and swept since its last edit, so the batched no-matches lookup covers it too.
            scanner = self._create_scanner(name=name)
            ReplayScanner.objects.filter(pk=scanner.pk).update(credit_limit=10_000)
            mark_edited_and_swept(scanner)
            return scanner

        one = settled_scanner("scanner-0")
        self._succeeded_observation(one, "seed-0")
        with CaptureQueriesContext(connection) as single_page:
            self.assertEqual(self.client.get(self.scanners_url).status_code, 200)

        for i in range(1, 5):
            extra = settled_scanner(f"scanner-{i}")
            self._succeeded_observation(extra, f"seed-{i}")
        with CaptureQueriesContext(connection) as five_page:
            self.assertEqual(self.client.get(self.scanners_url).status_code, 200)

        # Only the spend sources are asserted. Other parts of the endpoint may legitimately do per-row
        # work, and matching on table name survives a query refactor that keeps the property.
        def spend_queries(ctx: CaptureQueriesContext) -> int:
            return len([q for q in ctx.captured_queries if "replay_vision_replayobservation" in q["sql"]])

        self.assertEqual(spend_queries(five_page), spend_queries(single_page))


class TestCurrentPeriodBounds(SimpleTestCase):
    NOW = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
    MONTH_BOUNDS = (datetime(2026, 7, 1, tzinfo=UTC), datetime(2026, 8, 1, tzinfo=UTC))

    @parameterized.expand(
        [
            ("no_organization", None, MONTH_BOUNDS),
            ("no_usage", {}, MONTH_BOUNDS),
            (
                "current_billing_period",
                {"period": ["2026-07-10T00:00:00+00:00", "2026-08-10T00:00:00+00:00"]},
                (datetime(2026, 7, 10, tzinfo=UTC), datetime(2026, 8, 10, tzinfo=UTC)),
            ),
            (
                "stale_billing_period_rolls_forward_on_its_cadence",
                {"period": ["2026-05-10T00:00:00+00:00", "2026-06-10T00:00:00+00:00"]},
                (datetime(2026, 7, 10, tzinfo=UTC), datetime(2026, 8, 10, tzinfo=UTC)),
            ),
            (
                "naive_timestamps_treated_as_utc",
                {"period": ["2026-07-10T00:00:00", "2026-08-10T00:00:00"]},
                (datetime(2026, 7, 10, tzinfo=UTC), datetime(2026, 8, 10, tzinfo=UTC)),
            ),
        ]
    )
    def test_period_selection(self, _name: str, usage: dict | None, expected: tuple[datetime, datetime]) -> None:
        organization = Organization(usage=usage) if usage is not None else None
        self.assertEqual(_current_period_bounds(organization, self.NOW), BillingPeriod(*expected))


class TestScannerCreditLimitValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("null_is_allowed", None, True),
            ("one_is_allowed", 1, True),
            ("large_is_allowed", 1_000_000, True),
            ("int4_max_is_allowed", 2_147_483_647, True),
            ("zero_is_rejected", 0, False),
            ("negative_is_rejected", -1, False),
            ("over_int4_is_rejected", 2_147_483_648, False),
        ]
    )
    def test_credit_limit_bounds(self, _name: str, limit: int | None, expected_valid: bool) -> None:
        serializer = ReplayScannerSerializer(data={"credit_limit": limit}, partial=True)
        self.assertIs(serializer.is_valid(), expected_valid)
        if not expected_valid:
            self.assertIn("credit_limit", serializer.errors)
