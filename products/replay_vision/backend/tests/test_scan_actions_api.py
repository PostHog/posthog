from typing import Any

import time_machine
from unittest.mock import MagicMock, patch

from django.utils import timezone

from parameterized import parameterized
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.models import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.redis import get_client

from products.replay_vision.backend import quota
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.built_in_scans import BUILT_IN_SCANS, BuiltInScanKey
from products.replay_vision.backend.core.constants import (
    APPLY_SCANNER_EXECUTION_TIMEOUT,
    APPLY_SCANNER_WORKFLOW_NAME,
    build_apply_scanner_workflow_id,
)
from products.replay_vision.backend.enqueue_claims import _scanner_key, _team_key, pending_enqueue_claims_for_team
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_label import ReplayObservationLabel
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerOrigin
from products.replay_vision.backend.scan_trigger import WorkflowStartOutcome, start_apply_scanner_workflow
from products.replay_vision.backend.temporal.constants import on_demand_priority
from products.replay_vision.backend.tests.helpers import (
    FROZEN_TIME,
    _VisionAPITestCase,
    seed_scanner_spend,
    snapshot_for as _snapshot_for,
    unsynced_allowance,
)


@time_machine.travel(FROZEN_TIME, tick=False)
@patch("products.replay_vision.backend.scan_trigger.async_to_sync")
@patch("products.replay_vision.backend.scan_trigger.sync_connect")
class TestObserveAction(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scanner = self._create_scanner()
        # Claims from earlier tests' mocked starts are never released by an activity.
        get_client().delete(_team_key(self.team.id), _scanner_key(self.scanner.id))

    def observe_url(self, scanner_id: str) -> str:
        return f"{self.scanners_url}{scanner_id}/observe/"

    def test_no_scan_entrypoint_starts_without_ai_consent(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # This gate went in per-endpoint and was missed twice, on bulk_observe and then observe. Both
        # returned 202 for a scan that never ran, because create_observation fails closed on consent
        # once the workflow is already going. Covering all of them together is what stops a third.
        # Plain loop, not @parameterized: class-level @patch mis-orders expanded args.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        cases = [
            (f"{self.scanners_url}{self.scanner.id}/observe/", {"session_id": "s1"}),
            (f"{self.scanners_url}{self.scanner.id}/bulk_observe/", {"session_ids": ["s1"]}),
            (f"{self.scanners_url}inline_scan/", {"session_ids": ["s1"], "prompt": "did it fail?"}),
        ]
        for url, body in cases:
            resp = self.client.post(url, data=body, format="json")
            self.assertEqual(resp.status_code, 400, f"{url}: {resp.json()}")
            self.assertEqual(resp.json()["code"], "ai_data_processing_not_approved", url)
        start_workflow.assert_not_called()

    def test_a_settled_session_returns_the_existing_observation_and_starts_nothing(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # A terminal row owns the (scanner, session) slot for good, so starting a workflow would claim
        # an enqueue slot and burn a run only to lose the INSERT and hand back this same row.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        existing = ReplayObservation.objects.create(
            scanner=self.scanner,
            session_id="sess-settled",
            scanner_snapshot=_snapshot_for(self.scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
        )

        resp = self.client.post(
            self.observe_url(str(self.scanner.id)), data={"session_id": "sess-settled"}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["observation_id"], str(existing.id))
        start_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("row_persisted_drops_duplicate_claim", True, 0),
            ("row_not_yet_persisted_keeps_claim", False, 1),
        ]
    )
    def test_already_running_claim_follows_row_existence(
        self,
        mock_sync_connect: MagicMock,
        mock_async_to_sync: MagicMock,
        _name: str,
        row_exists: bool,
        expected_claims: int,
    ) -> None:
        # Resubmitting an active session must not mint a phantom claim on top of its persisted row,
        # but a claim for a run still inside the enqueue gap has to survive.
        session_id = "sess-running"
        if row_exists:
            ReplayObservation.objects.create(
                scanner=self.scanner,
                session_id=session_id,
                scanner_snapshot=_snapshot_for(self.scanner),
                triggered_by=ObservationTrigger.ON_DEMAND,
                status=ObservationStatus.PENDING,
            )
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock(
            side_effect=WorkflowAlreadyStartedError(
                workflow_id=build_apply_scanner_workflow_id(self.scanner.id, session_id),
                workflow_type=APPLY_SCANNER_WORKFLOW_NAME,
            )
        )

        _, outcome = start_apply_scanner_workflow(
            self.scanner, session_id, triggered_by_user_id=self.user.id, trigger=ObservationTrigger.ON_DEMAND
        )

        assert outcome is WorkflowStartOutcome.ALREADY_RUNNING
        assert pending_enqueue_claims_for_team(self.team.id) == expected_claims

    def test_stale_row_snapshot_self_corrects_after_claim(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # A row count staler than the claim decay grace must not admit past the cap: the post-claim
        # validation re-reads rows with the claim already registered.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        ReplayObservation.objects.create(
            scanner=self.scanner,
            session_id="already-running",
            scanner_snapshot=_snapshot_for(self.scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
            status=ObservationStatus.PENDING,
        )

        with (
            patch("products.replay_vision.backend.scan_trigger.MAX_IN_FLIGHT_APPLIES_PER_TEAM", 1),
            patch("products.replay_vision.backend.enqueue_claims.MAX_IN_FLIGHT_APPLIES_PER_TEAM", 1),
        ):
            _, outcome = start_apply_scanner_workflow(
                self.scanner,
                "sess-stale",
                triggered_by_user_id=self.user.id,
                trigger=ObservationTrigger.ON_DEMAND,
                team_in_flight_rows=0,
                scanner_in_flight_rows=0,
            )

        assert outcome is WorkflowStartOutcome.CAPPED
        start_workflow.assert_not_called()

    def test_observe_returns_workflow_id_and_starts_workflow(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_client = MagicMock()
        mock_sync_connect.return_value = mock_client
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow

        resp = self.client.post(self.observe_url(str(self.scanner.id)), data={"session_id": "sess-42"}, format="json")
        self.assertEqual(resp.status_code, 202, resp.json())

        expected_workflow_id = build_apply_scanner_workflow_id(self.scanner.id, "sess-42")
        self.assertEqual(resp.json(), {"workflow_id": expected_workflow_id})

        self.assertFalse(ReplayObservation.objects.filter(scanner=self.scanner, session_id="sess-42").exists())

        mock_async_to_sync.assert_called_once_with(mock_client.start_workflow)
        args, kwargs = start_workflow.call_args
        self.assertEqual(args[0], APPLY_SCANNER_WORKFLOW_NAME)
        self.assertEqual(kwargs["id"], expected_workflow_id)
        self.assertEqual(kwargs["execution_timeout"], APPLY_SCANNER_EXECUTION_TIMEOUT)
        self.assertEqual(kwargs["priority"], on_demand_priority(self.team.id))
        inputs = args[1]
        self.assertEqual(inputs.scanner_id, self.scanner.id)
        self.assertEqual(inputs.session_id, "sess-42")
        self.assertEqual(inputs.team_id, self.team.id)
        self.assertEqual(inputs.triggered_by, ObservationTrigger.ON_DEMAND)
        self.assertEqual(inputs.triggered_by_user_id, self.user.id)
        # On-demand applies carry the scanner id so they count toward the sweep's in-flight cap.
        scanner_attrs = kwargs["search_attributes"]
        self.assertTrue(
            any(p.key.name == "PostHogScannerId" and p.value == str(self.scanner.id) for p in scanner_attrs)
        )

    def test_observe_dedup_uses_deterministic_workflow_id(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow

        first = self.client.post(self.observe_url(str(self.scanner.id)), data={"session_id": "sess-dup"}, format="json")
        second = self.client.post(
            self.observe_url(str(self.scanner.id)), data={"session_id": "sess-dup"}, format="json"
        )
        self.assertEqual(first.json()["workflow_id"], second.json()["workflow_id"])

    def test_observe_rejects_missing_session_id(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        resp = self.client.post(self.observe_url(str(self.scanner.id)), data={}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["attr"], "session_id")

    def test_observe_rejects_too_long_session_id(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        resp = self.client.post(
            self.observe_url(str(self.scanner.id)),
            data={"session_id": "x" * 129},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["attr"], "session_id")

    def test_observe_workflow_id_fits_observation_column_at_max_input(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Catches widening session_id without re-checking the workflow_id column ceiling.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        max_session_id = "x" * 128

        resp = self.client.post(
            self.observe_url(str(self.scanner.id)), data={"session_id": max_session_id}, format="json"
        )
        self.assertEqual(resp.status_code, 202, resp.json())
        workflow_id = resp.json()["workflow_id"]
        max_length = ReplayObservation._meta.get_field("workflow_id").max_length
        assert max_length is not None
        self.assertLessEqual(len(workflow_id), max_length)

    def test_observe_dispatch_failure_returns_503(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock(side_effect=RuntimeError("temporal unavailable"))
        mock_async_to_sync.return_value = start_workflow

        resp = self.client.post(
            self.observe_url(str(self.scanner.id)), data={"session_id": "sess-broken"}, format="json"
        )
        self.assertEqual(resp.status_code, 503)
        self.assertFalse(ReplayObservation.objects.filter(scanner=self.scanner, session_id="sess-broken").exists())

    def test_observe_workflow_already_started_is_treated_as_success(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        coalesced_workflow_id = build_apply_scanner_workflow_id(self.scanner.id, "sess-coalesce")
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock(
            side_effect=WorkflowAlreadyStartedError(
                workflow_id=coalesced_workflow_id,
                workflow_type=APPLY_SCANNER_WORKFLOW_NAME,
            )
        )
        mock_async_to_sync.return_value = start_workflow

        resp = self.client.post(
            self.observe_url(str(self.scanner.id)), data={"session_id": "sess-coalesce"}, format="json"
        )
        self.assertEqual(resp.status_code, 202, resp.json())
        self.assertEqual(resp.json(), {"workflow_id": coalesced_workflow_id})

    def test_observe_workflow_already_started_with_mismatched_id_returns_503(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Mismatched workflow_id must not silently 202 under a future id_reuse_policy.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock(
            side_effect=WorkflowAlreadyStartedError(
                workflow_id="some-unrelated-workflow-id",
                workflow_type=APPLY_SCANNER_WORKFLOW_NAME,
            )
        )
        mock_async_to_sync.return_value = start_workflow

        resp = self.client.post(
            self.observe_url(str(self.scanner.id)), data={"session_id": "sess-mismatch"}, format="json"
        )
        self.assertEqual(resp.status_code, 503, resp.json())

    def test_observe_returns_429_when_the_atomic_claim_is_refused(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The snapshot pre-check can pass while a racing request holds the last slot; the atomic claim
        # is the authoritative gate, so its refusal must surface as 429 and start no workflow.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow

        with patch("products.replay_vision.backend.scan_trigger.try_claim_enqueue_slot", return_value=False):
            resp = self.client.post(
                self.observe_url(str(self.scanner.id)), data={"session_id": "sess-capped"}, format="json"
            )

        self.assertEqual(resp.status_code, 429, resp.json())
        start_workflow.assert_not_called()
        self.assertFalse(ReplayObservation.objects.filter(scanner=self.scanner, session_id="sess-capped").exists())

    def test_quota_blocked_observe_reports_exhaustion(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # A quota-blocked 402 must still report the exhaustion event.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        exhausted = MagicMock(credit_limit=500, period_end=timezone.now(), awaiting_billing_sync=False)
        with patch("products.replay_vision.backend.scan_trigger.quota_state", return_value=exhausted):
            with patch("products.replay_vision.backend.api.scanners.scan_actions.report_user_action") as report:
                resp = self.client.post(
                    self.observe_url(str(self.scanner.id)), data={"session_id": "sess-quota"}, format="json"
                )

        self.assertEqual(resp.status_code, 402, resp.json())
        report.assert_called_once()
        self.assertEqual(report.call_args.args[1], "replay_vision_quota_exhausted")
        self.assertEqual(report.call_args.args[2]["trigger"], "on_demand")

    def test_observe_waits_for_billing_to_sync_an_unsynced_org(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow

        with patch.object(quota, "UNSYNCED_ALLOWANCE", None):
            resp = self.client.post(
                self.observe_url(str(self.scanner.id)), data={"session_id": "sess-unsynced"}, format="json"
            )

        self.assertEqual((resp.status_code, resp.json()["code"]), (503, "billing_sync_pending"))
        start_workflow.assert_not_called()

    def test_observe_is_refused_when_the_scanner_limit_is_reached(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=1)

        resp = self.client.post(self.observe_url(str(self.scanner.id)), data={"session_id": "sess-42"}, format="json")

        self.assertEqual(resp.status_code, 402, resp.json())
        self.assertIn("scanner", resp.json()["detail"].lower())
        mock_async_to_sync.assert_not_called()

    def test_observe_scanner_limit_does_not_report_org_quota_exhaustion(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # A self-imposed per-scanner cap must never fire the org-exhaustion event: that metric means
        # "the org ran out of credits", not "this scanner hit the limit its owner chose".
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=1)

        with patch("products.replay_vision.backend.api.scanners.scan_actions.report_user_action") as report:
            resp = self.client.post(
                self.observe_url(str(self.scanner.id)), data={"session_id": "sess-42"}, format="json"
            )

        self.assertEqual(resp.status_code, 402, resp.json())
        report.assert_not_called()

    def test_observe_is_unaffected_when_no_scanner_limit_is_set(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        resp = self.client.post(self.observe_url(str(self.scanner.id)), data={"session_id": "sess-42"}, format="json")

        self.assertEqual(resp.status_code, 202, resp.json())


@patch("products.replay_vision.backend.scan_trigger.async_to_sync")
@patch("products.replay_vision.backend.scan_trigger.sync_connect")
class TestBulkObserveAction(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scanner = self._create_scanner()

    def bulk_url(self, scanner_id: str) -> str:
        return f"{self.scanners_url}{scanner_id}/bulk_observe/"

    def _in_flight(self, session_id: str) -> None:
        ReplayObservation.objects.create(
            scanner=self.scanner,
            session_id=session_id,
            scanner_snapshot=_snapshot_for(self.scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
            status=ObservationStatus.PENDING,
        )

    def test_starts_a_scan_per_session_and_reports_started(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow

        resp = self.client.post(
            self.bulk_url(str(self.scanner.id)), data={"session_ids": ["a", "b", "c"]}, format="json"
        )
        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 3)
        self.assertEqual([r["scan_outcome"] for r in body["results"]], ["started", "started", "started"])
        self.assertEqual(start_workflow.call_count, 3)

    def test_deduplicates_session_ids(self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock) -> None:
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow

        resp = self.client.post(
            self.bulk_url(str(self.scanner.id)), data={"session_ids": ["dup", "dup", "other"]}, format="json"
        )
        self.assertEqual(resp.status_code, 202, resp.json())
        # The repeated id collapses to one — a second start would be a wasted no-op.
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["dup", "other"])
        self.assertEqual(start_workflow.call_count, 2)

    def test_scans_what_fits_under_the_in_flight_cap_and_skips_the_rest(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        # Two slots already used against a cap of 3 → only one new scan fits; the other two are skipped.
        self._in_flight("running-1")
        self._in_flight("running-2")

        with patch("products.replay_vision.backend.scanning.MAX_IN_FLIGHT_APPLIES_PER_SCANNER", 3):
            resp = self.client.post(
                self.bulk_url(str(self.scanner.id)), data={"session_ids": ["x", "y", "z"]}, format="json"
            )
        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 1)
        self.assertEqual([r["scan_outcome"] for r in body["results"]], ["started", "skipped_limit", "skipped_limit"])

    def test_skips_for_quota_when_the_credit_budget_is_the_tighter_limit(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        # Enough in-flight headroom, but only one observation's worth of credits left → quota is the
        # binding limit, so the skip reason must say quota, not in-flight.
        cost = observation_credits_for_model(self.scanner.model)
        with unsynced_allowance(credit_limit=cost):
            with patch("products.replay_vision.backend.api.scanners.scan_actions.report_user_action") as report:
                resp = self.client.post(
                    self.bulk_url(str(self.scanner.id)), data={"session_ids": ["p", "q"]}, format="json"
                )
        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 1)
        self.assertEqual([r["scan_outcome"] for r in body["results"]], ["started", "skipped_quota"])
        events = [call.args[1] for call in report.call_args_list]
        self.assertEqual(events, ["replay_vision_bulk_scan_started", "replay_vision_quota_exhausted"])
        self.assertEqual(report.call_args.args[2]["trigger"], "bulk")
        # `requested` minus `started` says two sessions produced nothing but never that quota was why.
        bulk_properties = report.call_args_list[0].args[2]
        self.assertEqual(bulk_properties["outcome_skipped_quota"], 1)
        self.assertEqual(bulk_properties["outcome_started"], 1)
        # Every outcome is reported, so an untaken path is a measured zero rather than a missing key.
        self.assertEqual(bulk_properties["outcome_already_scanned"], 0)
        self.assertEqual(
            sum(value for key, value in bulk_properties.items() if key.startswith("outcome_")),
            bulk_properties["requested"],
        )

    def test_bulk_observe_reports_the_scanner_limit_as_the_skip_reason(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The scanner's own limit is tighter than the wide-open org and in-flight caps, so every
        # session must be skipped under the scanner-specific reason, not the generic quota one.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        cost = observation_credits_for_model(self.scanner.model)
        seed_scanner_spend(self.scanner, cost)
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=cost)

        resp = self.client.post(
            self.bulk_url(str(self.scanner.id)), data={"session_ids": ["s-1", "s-2"]}, format="json"
        )

        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 0)
        self.assertEqual({r["scan_outcome"] for r in body["results"]}, {"skipped_scanner_limit"})

    @parameterized.expand(
        [
            # Tied limits: the scanner limit names itself, since it's the one the user can raise.
            ("tied", 1, 1, "skipped_scanner_limit"),
            # Org limit strictly tighter than the scanner's own: the org quota is the binding reason.
            ("org_strictly_tighter", 2, 1, "skipped_quota"),
        ]
    )
    def test_bulk_observe_scanner_limit_tie_with_org_limit_wins_the_label(
        self,
        mock_sync_connect: MagicMock,
        mock_async_to_sync: MagicMock,
        _name: str,
        scanner_limit_multiplier: int,
        org_quota_multiplier: int,
        expected_outcome: str,
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        cost = observation_credits_for_model(self.scanner.model)
        seed_scanner_spend(self.scanner, cost)
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=cost * scanner_limit_multiplier)

        with unsynced_allowance(credit_limit=cost * org_quota_multiplier):
            resp = self.client.post(
                self.bulk_url(str(self.scanner.id)), data={"session_ids": ["s-1", "s-2"]}, format="json"
            )

        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 0)
        self.assertEqual({r["scan_outcome"] for r in body["results"]}, {expected_outcome})

    def test_bulk_observe_scanner_limit_does_not_report_org_quota_exhaustion(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        cost = observation_credits_for_model(self.scanner.model)
        seed_scanner_spend(self.scanner, cost)
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=cost)

        with patch("products.replay_vision.backend.api.scanners.scan_actions.report_user_action") as report:
            resp = self.client.post(self.bulk_url(str(self.scanner.id)), data={"session_ids": ["s-1"]}, format="json")

        self.assertEqual(resp.status_code, 202, resp.json())
        events = [call.args[1] for call in report.call_args_list]
        self.assertEqual(events, ["replay_vision_bulk_scan_started"])

    def test_bulk_observe_partial_fit_starts_what_the_scanner_limit_affords(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Room for exactly two more observations and three sessions requested: the batch starts two
        # and labels the remainder with the scanner-specific reason.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        cost = observation_credits_for_model(self.scanner.model)
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=2 * cost)

        resp = self.client.post(
            self.bulk_url(str(self.scanner.id)), data={"session_ids": ["p-1", "p-2", "p-3"]}, format="json"
        )

        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 2)
        self.assertEqual([r["scan_outcome"] for r in body["results"]], ["started", "started", "skipped_scanner_limit"])

    def test_bulk_observe_is_unaffected_when_no_scanner_limit_is_set(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        resp = self.client.post(
            self.bulk_url(str(self.scanner.id)), data={"session_ids": ["a", "b", "c"]}, format="json"
        )

        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 3)
        self.assertEqual([r["scan_outcome"] for r in body["results"]], ["started", "started", "started"])

    def test_quota_bound_batch_that_fits_does_not_report_exhaustion(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()

        def _start(*args: Any, **kwargs: Any) -> None:
            if kwargs["id"] == build_apply_scanner_workflow_id(self.scanner.id, "already"):
                raise WorkflowAlreadyStartedError(workflow_id=kwargs["id"], workflow_type=APPLY_SCANNER_WORKFLOW_NAME)

        mock_async_to_sync.return_value = MagicMock(side_effect=_start)
        # Claims left by earlier tests' mocked starts would shrink the in-flight headroom below the quota.
        get_client().delete(_team_key(self.team.id), _scanner_key(self.scanner.id))
        # Quota is the tighter limit, but the whole batch fits under it: one session is merely
        # already running, so no exhaustion should be reported.
        cost = observation_credits_for_model(self.scanner.model)
        with unsynced_allowance(credit_limit=2 * cost):
            with patch("products.replay_vision.backend.api.scanners.scan_actions.report_user_action") as report:
                resp = self.client.post(
                    self.bulk_url(str(self.scanner.id)), data={"session_ids": ["already", "b"]}, format="json"
                )
        self.assertEqual(resp.status_code, 202, resp.json())
        self.assertEqual([r["scan_outcome"] for r in resp.json()["results"]], ["already_running", "started"])
        self.assertEqual([call.args[1] for call in report.call_args_list], ["replay_vision_bulk_scan_started"])

    def test_concurrent_claim_exhaustion_maps_to_skipped_limit(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The headroom pre-slice passed, but a racing request consumed the remaining slots before we
        # could start — the atomic claim refuses, and the result must read as the limit, not a failure.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        with patch(
            "products.replay_vision.backend.scan_trigger.try_claim_enqueue_slot", side_effect=[True, False]
        ) as claim:
            resp = self.client.post(
                self.bulk_url(str(self.scanner.id)), data={"session_ids": ["a", "b", "c"]}, format="json"
            )

        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 1)
        self.assertEqual([r["scan_outcome"] for r in body["results"]], ["started", "skipped_limit", "skipped_limit"])
        # The refused claim short-circuits the batch; no third claim attempt is made.
        self.assertEqual(claim.call_count, 2)

    def test_already_running_session_is_a_no_op_and_consumes_no_headroom(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()

        def _start(*args: Any, **kwargs: Any) -> None:
            # The first session is already running elsewhere; the rest start normally.
            if kwargs["id"] == build_apply_scanner_workflow_id(self.scanner.id, "already"):
                raise WorkflowAlreadyStartedError(workflow_id=kwargs["id"], workflow_type=APPLY_SCANNER_WORKFLOW_NAME)

        mock_async_to_sync.return_value = MagicMock(side_effect=_start)

        resp = self.client.post(
            self.bulk_url(str(self.scanner.id)), data={"session_ids": ["already", "fresh"]}, format="json"
        )
        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertEqual(body["started"], 1)
        self.assertEqual([r["scan_outcome"] for r in body["results"]], ["already_running", "started"])

    def test_rejects_empty_and_oversized_batches(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        empty = self.client.post(self.bulk_url(str(self.scanner.id)), data={"session_ids": []}, format="json")
        self.assertEqual(empty.status_code, 400)
        too_many = self.client.post(
            self.bulk_url(str(self.scanner.id)),
            data={"session_ids": [f"s{i}" for i in range(201)]},
            format="json",
        )
        self.assertEqual(too_many.status_code, 400)


@time_machine.travel(FROZEN_TIME, tick=False)
@patch("products.replay_vision.backend.scan_trigger.async_to_sync")
@patch("products.replay_vision.backend.scan_trigger.sync_connect")
class TestRetryActions(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scanner = self._create_scanner()

    def _create_failed(self, session_id: str) -> ReplayObservation:
        return ReplayObservation.objects.create(
            scanner=self.scanner,
            session_id=session_id,
            scanner_snapshot=_snapshot_for(self.scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
            status=ObservationStatus.FAILED,
            error_reason="internal_error:boom",
            completed_at=timezone.now(),
        )

    def retry_url(self, observation_id: str) -> str:
        return f"{self.observations_url(str(self.scanner.id))}{observation_id}/retry/"

    def test_retry_deletes_row_and_starts_workflow(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_client = MagicMock()
        mock_sync_connect.return_value = mock_client
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        observation = self._create_failed("sess-retry")

        resp = self.client.post(self.retry_url(str(observation.id)))
        self.assertEqual(resp.status_code, 202, resp.json())

        expected_workflow_id = build_apply_scanner_workflow_id(self.scanner.id, "sess-retry")
        self.assertEqual(resp.json(), {"workflow_id": expected_workflow_id})
        self.assertFalse(ReplayObservation.objects.filter(id=observation.id).exists())

        args, kwargs = start_workflow.call_args
        self.assertEqual(kwargs["id"], expected_workflow_id)
        inputs = args[1]
        self.assertEqual(inputs.triggered_by, ObservationTrigger.RETRY)
        self.assertEqual(inputs.triggered_by_user_id, self.user.id)

    def test_retry_accepts_ineligible_observation(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Ineligibility can be a timing artifact (snapshots that finished ingesting after the scan), and the
        # UNIQUE(scanner, session_id) row would otherwise lock the session out of this scanner forever.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        observation = ReplayObservation.objects.create(
            scanner=self.scanner,
            session_id="sess-ineligible",
            scanner_snapshot=_snapshot_for(self.scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
            status=ObservationStatus.INELIGIBLE,
            error_reason="no_snapshots:No snapshots after processing",
            completed_at=timezone.now(),
        )

        resp = self.client.post(self.retry_url(str(observation.id)))
        self.assertEqual(resp.status_code, 202, resp.json())
        self.assertFalse(ReplayObservation.objects.filter(id=observation.id).exists())
        args, _kwargs = start_workflow.call_args
        self.assertEqual(args[1].triggered_by, ObservationTrigger.RETRY)

    def test_retry_keeps_row_when_ai_consent_is_off(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The replacement workflow fails closed at create time when consent is off, so letting the retry
        # delete the row first would leave the recording looking unscanned with no way to get a row back.
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        observation = self._create_failed("sess-no-consent")
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()

        resp = self.client.post(self.retry_url(str(observation.id)))
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["code"], "ai_data_processing_not_approved")
        self.assertTrue(ReplayObservation.objects.filter(id=observation.id).exists())
        start_workflow.assert_not_called()

    def test_retry_reports_status_before_consent(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Both paths 400, so only the message distinguishes them. A succeeded observation should hear
        # that it isn't retryable, not that the org needs to turn on AI.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        observation = self._create_failed("sess-order")
        ReplayObservation.objects.filter(id=observation.id).update(status=ObservationStatus.SUCCEEDED)
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()

        resp = self.client.post(self.retry_url(str(observation.id)))

        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertIn("retried", resp.json()["detail"])

    def test_retry_rejects_non_terminal_statuses(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Plain loop, not @parameterized: class-level @patch mis-orders expanded args.
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        cases = [
            (ObservationStatus.SUCCEEDED, timezone.now()),
            (ObservationStatus.PENDING, None),
            (ObservationStatus.RUNNING, None),
        ]
        for status_value, completed_at in cases:
            with self.subTest(status=status_value):
                observation = ReplayObservation.objects.create(
                    scanner=self.scanner,
                    session_id=f"sess-keep-{status_value}",
                    scanner_snapshot=_snapshot_for(self.scanner),
                    triggered_by=ObservationTrigger.SCHEDULE,
                    status=status_value,
                    error_reason="",
                    completed_at=completed_at,
                )

                resp = self.client.post(self.retry_url(str(observation.id)))
                self.assertEqual(resp.status_code, 400, resp.json())
                self.assertTrue(ReplayObservation.objects.filter(id=observation.id).exists())
                start_workflow.assert_not_called()

    def test_retry_keeps_row_when_quota_exhausted(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        observation = self._create_failed("sess-quota")

        exhausted = MagicMock(exhausted=True, credit_limit=500, period_end=timezone.now(), awaiting_billing_sync=False)
        with patch("products.replay_vision.backend.scan_trigger.quota_state", return_value=exhausted):
            resp = self.client.post(self.retry_url(str(observation.id)))
        self.assertEqual(resp.status_code, 402, resp.json())
        self.assertTrue(ReplayObservation.objects.filter(id=observation.id).exists())
        start_workflow.assert_not_called()

    def test_retry_keeps_row_when_the_scanners_own_limit_is_reached(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Retry deletes the failed row before dispatching; without this gate the refused replacement
        # leaves the row gone while the caller is told the retry started.
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        observation = self._create_failed("sess-scanner-limit")
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(
            credit_limit=observation_credits_for_model(self.scanner.model) - 1
        )

        resp = self.client.post(self.retry_url(str(observation.id)))

        self.assertEqual(resp.status_code, 402, resp.json())
        self.assertTrue(ReplayObservation.objects.filter(id=observation.id).exists())
        start_workflow.assert_not_called()

    def test_retry_dispatch_failure_returns_503_with_row_and_label_restored(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The replacement run never started, so the failed row must come back instead of leaving the
        # recording looking unscanned while the usage ledger still counts the failed attempt. The delete
        # cascades the shared rating away, so restoring only the row silently loses the team's feedback
        # while the response claims the observation was kept.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock(side_effect=RuntimeError("temporal unavailable"))
        observation = self._create_failed("sess-broken")
        original_created_at = observation.created_at
        label = ReplayObservationLabel.objects.create(
            observation=observation, team=self.team, is_correct=False, feedback="missed the error banner"
        )

        resp = self.client.post(self.retry_url(str(observation.id)))
        self.assertEqual(resp.status_code, 503)
        # `detail` is what the frontend toast surfaces; `error` would be silently dropped.
        self.assertIn("was kept", resp.json()["detail"])
        restored = ReplayObservation.objects.get(id=observation.id)
        self.assertEqual(restored.status, ObservationStatus.FAILED)
        self.assertEqual(restored.created_at, original_created_at)
        restored_label = ReplayObservationLabel.objects.get(observation_id=observation.id)
        self.assertEqual(restored_label.id, label.id)
        self.assertFalse(restored_label.is_correct)
        self.assertEqual(restored_label.feedback, "missed the error banner")
        self.assertEqual(restored_label.created_at, label.created_at)

    def test_retry_returns_429_and_keeps_row_and_label_when_the_atomic_claim_is_refused(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The claim can refuse after the snapshot pre-check passed. Claiming before the delete keeps a
        # capped retry a pure no-op: deleting first would cascade away the team's rating on a request
        # that changes nothing.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        observation = self._create_failed("sess-capped")
        original_created_at = observation.created_at
        ReplayObservationLabel.objects.create(
            observation=observation, team=self.team, is_correct=False, feedback="missed the error banner"
        )

        with patch("products.replay_vision.backend.scan_trigger.try_claim_enqueue_slot", return_value=False):
            resp = self.client.post(self.retry_url(str(observation.id)))

        self.assertEqual(resp.status_code, 429, resp.json())
        start_workflow.assert_not_called()
        restored = ReplayObservation.objects.get(id=observation.id)
        self.assertEqual(restored.status, ObservationStatus.FAILED)
        self.assertEqual(restored.created_at, original_created_at)
        self.assertEqual(
            ReplayObservationLabel.objects.get(observation_id=observation.id).feedback, "missed the error banner"
        )

    def test_retry_reports_409_when_the_replacement_run_already_holds_the_session(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # A start we couldn't confirm may still have persisted its own row for this (scanner, session).
        # Restoring on top of it violates the unique constraint, which used to surface as a 500.
        observation = self._create_failed("sess-raced")

        def start_and_take_the_slot(*args, **kwargs):
            ReplayObservation.objects.create(
                scanner=self.scanner,
                session_id="sess-raced",
                scanner_snapshot=_snapshot_for(self.scanner),
                triggered_by=ObservationTrigger.RETRY,
                status=ObservationStatus.PENDING,
            )
            raise RuntimeError("temporal unavailable")

        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock(side_effect=start_and_take_the_slot)

        resp = self.client.post(self.retry_url(str(observation.id)))

        self.assertEqual(resp.status_code, 409, resp.json())
        self.assertIn("still finishing", resp.json()["detail"])
        self.assertEqual(ReplayObservation.objects.filter(scanner=self.scanner, session_id="sess-raced").count(), 1)

    def _personal_api_key(self, scopes: list[str]) -> str:
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="retry-test",
            user=self.user,
            secure_value=hash_key_value(value),
            scopes=scopes,
        )
        return value

    def test_retry_scope_enforcement_for_personal_api_keys(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The write scope comes from the @action decorator; losing it would let read-scoped keys retry.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        observation = self._create_failed("sess-scopes")
        read_key = self._personal_api_key(["replay_scanner:read", "session_recording:read"])
        write_key = self._personal_api_key(["replay_scanner:write", "session_recording:read"])

        denied = self.client.post(self.retry_url(str(observation.id)), HTTP_AUTHORIZATION=f"Bearer {read_key}")
        self.assertEqual(denied.status_code, 403, denied.json())
        self.assertTrue(ReplayObservation.objects.filter(id=observation.id).exists())

        allowed = self.client.post(self.retry_url(str(observation.id)), HTTP_AUTHORIZATION=f"Bearer {write_key}")
        self.assertEqual(allowed.status_code, 202, allowed.json())

    def test_retry_denied_without_scanner_editor_access(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The session route's get_object only checks the observation row; retry must object-check the scanner.
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        observation = self._create_failed("sess-rbac")
        self._restrict_scanner(self.scanner, "viewer")

        resp = self.client.post(f"/api/environments/{self.team.id}/vision/observations/{observation.id}/retry/")
        self.assertEqual(resp.status_code, 403, resp.json())
        self.assertTrue(ReplayObservation.objects.filter(id=observation.id).exists())
        start_workflow.assert_not_called()

    def test_retry_conflict_when_previous_run_still_active(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        observation = self._create_failed("sess-still-running")
        workflow_id = build_apply_scanner_workflow_id(self.scanner.id, "sess-still-running")
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock(
            side_effect=WorkflowAlreadyStartedError(workflow_id=workflow_id, workflow_type=APPLY_SCANNER_WORKFLOW_NAME)
        )

        resp = self.client.post(self.retry_url(str(observation.id)))
        self.assertEqual(resp.status_code, 409, resp.json())
        # The restart was blocked, so the failed row is restored and the retry can be attempted again.
        self.assertTrue(ReplayObservation.objects.filter(id=observation.id).exists())

    def test_retry_works_on_session_scoped_route(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The replay-page dock retries through /vision/observations/, not the scanner-nested route.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        observation = self._create_failed("sess-dock")

        resp = self.client.post(f"/api/environments/{self.team.id}/vision/observations/{observation.id}/retry/")
        self.assertEqual(resp.status_code, 202, resp.json())
        self.assertFalse(ReplayObservation.objects.filter(id=observation.id).exists())


@patch("products.replay_vision.backend.scan_trigger.async_to_sync")
@patch("products.replay_vision.backend.scan_trigger.sync_connect")
class TestInlineScanAction(_VisionAPITestCase):
    @property
    def inline_url(self) -> str:
        return f"{self.scanners_url}inline_scan/"

    def _payload(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"session_ids": ["sess-1"], "prompt": "did the user rage click?"}
        payload.update(overrides)
        return payload

    def _scan(self, **overrides: Any):
        return self.client.post(self.inline_url, data=self._payload(**overrides), format="json")

    def _finished_observation(self, scan_id: str, session_id: str) -> ReplayObservation:
        # The create activity runs in Temporal, which these tests mock out, so stand the row up directly.
        scanner = ReplayScanner.all_origins.get(id=scan_id)
        return ReplayObservation.objects.create(
            scanner=scanner,
            session_id=session_id,
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
        )

    def _assert_refused(self, payload: dict[str, Any], attr: str) -> None:
        resp = self.client.post(self.inline_url, data=payload, format="json")
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], attr)

    def test_experiment_type_is_refused(self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock) -> None:
        # Inline scans skip the saved-scanner access check and the variant attribution, so an
        # experiment-type inline scan would read an experiment's population with neither.
        self._assert_refused(
            self._payload(scanner_type="experiment", scanner_config={"experiment_id": 1}), "scanner_type"
        )

    def test_a_built_in_scan_refuses_a_prompt_of_its_own(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        self._assert_refused(self._payload(built_in="summarize_recording"), "built_in")

    def test_a_scan_needs_a_prompt_or_a_built_in(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        self._assert_refused({"session_ids": ["sess-1"]}, "prompt")

    def test_the_built_in_summary_lands_on_the_summarize_buttons_existing_scanner(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Projects already hold the button's scanner, keyed by the prompt it used to send. Asking by name
        # must resolve that same row, or every earlier summary is stranded under it.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        summary = BUILT_IN_SCANS[BuiltInScanKey.SUMMARIZE_RECORDING]

        by_prompt = self._scan(prompt=summary.prompt, scanner_type="summarizer", scanner_config={"length": "medium"})
        by_name = self.client.post(
            self.inline_url, data={"session_ids": ["sess-2"], "built_in": "summarize_recording"}, format="json"
        )

        self.assertEqual(by_prompt.json()["scan_id"], by_name.json()["scan_id"])
        scanner = ReplayScanner.all_origins.get(id=by_name.json()["scan_id"])
        self.assertEqual(scanner.prompt_question, summary.question)

    def test_a_fully_refused_scan_still_reports_the_request(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # A batch where nothing starts mints no scanner, but the request still happened. The endpoint must
        # report it, or the refused batches drop out of the request count and bias every rate built on it.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        with unsynced_allowance(credit_limit=0):
            with patch("products.replay_vision.backend.api.scanners.scan_actions.report_user_action") as report:
                resp = self._scan()

        self.assertEqual(resp.status_code, 202, resp.json())
        self.assertIsNone(resp.json()["scan_id"])
        events = [call.args[1] for call in report.call_args_list]
        self.assertIn("replay_vision_inline_scan_requested", events)
        properties = report.call_args_list[events.index("replay_vision_inline_scan_requested")].args[2]
        self.assertIsNone(properties["scan_id"])
        self.assertEqual(properties["started"], 0)
        self.assertEqual(properties["requested"], 1)
        self.assertEqual(properties["outcome_skipped_quota"], 1)

    def test_same_prompt_reuses_one_scan_and_a_different_prompt_gets_its_own(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The whole point of keying on the config: re-asking must not mint a second scanner (and so a
        # second copy of every observation), while a different question must not land in the first's results.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        first = self._scan()
        again = self._scan(session_ids=["sess-2"])
        other = self._scan(prompt="did the user rage click twice?")

        self.assertEqual(first.json()["scan_id"], again.json()["scan_id"])
        self.assertNotEqual(first.json()["scan_id"], other.json()["scan_id"])
        self.assertEqual(ReplayScanner.all_origins.filter(origin=ScannerOrigin.INLINE).count(), 2)

    def test_a_scan_id_cannot_be_edited_as_a_scanner(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # An editable inline scanner is two bugs: PATCHing scanner_config leaves inline_key pointing at the
        # old config, and PATCHing enabled turns a row with an empty query into a sweep over every recording.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        scan_id = self._scan().json()["scan_id"]

        for payload in ({"scanner_config": {"prompt": "something else"}}, {"enabled": True, "sampling_rate": 0.5}):
            resp = self.client.patch(f"{self.scanners_url}{scan_id}/", data=payload, format="json")
            self.assertEqual(resp.status_code, 404, resp.content)

        scanner = ReplayScanner.all_origins.get(id=scan_id)
        self.assertFalse(scanner.enabled)
        self.assertEqual(scanner.scanner_config, {"prompt": "did the user rage click?"})

    def test_scans_stay_out_of_the_teams_scanner_surfaces(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # A scan is not a scanner the team configured, so it must not show up where they're presented or
        # counted — including the usage report, which counts through the same default manager.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        configured = self._create_scanner()
        scan_id = self._scan().json()["scan_id"]

        listed = self.client.get(self.scanners_url).json()["results"]
        self.assertEqual([r["id"] for r in listed], [str(configured.id)])
        self.assertNotIn(scan_id, [r["id"] for r in listed])
        self.assertEqual(self.client.get(f"{self.scanners_url}stats/").json()["total"], 1)

    def test_a_used_up_quota_starts_nothing_and_leaves_no_scanner_behind(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Minting before checking headroom means an org over quota accumulates a permanent row per
        # question it was never able to answer.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow

        with unsynced_allowance(credit_limit=0):
            resp = self._scan(session_ids=["sess-1", "sess-2"])

        self.assertEqual(resp.status_code, 202, resp.json())
        body = resp.json()
        self.assertIsNone(body["scan_id"])
        self.assertEqual(body["started"], 0)
        self.assertEqual([r["scan_outcome"] for r in body["results"]], ["skipped_quota", "skipped_quota"])
        self.assertFalse(ReplayScanner.all_origins.filter(origin=ScannerOrigin.INLINE).exists())
        start_workflow.assert_not_called()

    def test_a_finished_session_reports_already_scanned_without_starting_a_workflow(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # A terminal row makes (scanner, session) permanently taken, so starting a workflow would burn a
        # run only to lose the INSERT and hand back the row we can already see.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock(return_value=MagicMock())
        mock_async_to_sync.return_value = start_workflow
        scan_id = self._scan().json()["scan_id"]
        self._finished_observation(scan_id, "sess-1")
        start_workflow.reset_mock()

        resp = self._scan(session_ids=["sess-1", "sess-3"])

        outcomes = {r["session_id"]: r["scan_outcome"] for r in resp.json()["results"]}
        self.assertEqual(outcomes["sess-1"], "already_scanned")
        self.assertEqual(outcomes["sess-3"], "started")
        self.assertEqual(start_workflow.call_count, 1)

    def test_results_are_readable_through_the_scan_id(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The observations endpoint is the only way back to an inline scan's output, so it has to resolve
        # a scanner the scanner endpoints deliberately refuse to.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        scan_id = self._scan().json()["scan_id"]
        self._finished_observation(scan_id, "sess-1")

        resp = self.client.get(self.observations_url(scan_id))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["sess-1"])
        # Marked inline so a reader knows not to offer a link to the scanner: those endpoints 404 on it.
        self.assertEqual([r["scanner_origin"] for r in resp.json()["results"]], ["inline"])

    def test_a_configured_scanners_observations_are_marked_configured(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The other half of the flag. Without it every observation reads as unlinkable and the scanner
        # breadcrumb disappears for the configured scanners that do have a page.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        scanner = self._create_scanner()
        self._finished_observation(str(scanner.id), "sess-1")

        resp = self.client.get(self.observations_url(str(scanner.id)))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual([r["scanner_origin"] for r in resp.json()["results"]], ["configured"])

    def test_requires_ai_consent(self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock) -> None:
        # New call site into the LLM path, so it needs its own consent gate rather than inheriting one.
        mock_sync_connect.return_value = MagicMock()
        start_workflow = MagicMock()
        mock_async_to_sync.return_value = start_workflow
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()

        resp = self._scan()

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(ReplayScanner.all_origins.filter(origin=ScannerOrigin.INLINE).exists())
        start_workflow.assert_not_called()
