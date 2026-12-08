import time
import uuid
import datetime as dt
import threading

import pytest
import time_machine
from unittest.mock import patch

from django.conf import settings
from django.db import IntegrityError, OperationalError, connections, transaction
from django.utils import timezone

import psycopg.errors
from asgiref.sync import sync_to_async
from parameterized import parameterized
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from posthog.models import Organization, Team
from posthog.models.user import User
from posthog.redis import get_client
from posthog.test.waiting import wait_until

from products.exports.backend.models.exported_asset import ExportedAsset
from products.replay_vision.backend import quota
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.capacity import InFlight
from products.replay_vision.backend.enqueue_claims import (
    _RELEASE_GRACE_SECONDS,
    pending_enqueue_claims,
    pending_enqueue_claims_for_scanner,
    try_claim_enqueue_slot,
)
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_label import ReplayObservationLabel
from products.replay_vision.backend.models.replay_observation_view import ReplayObservationView
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerType
from products.replay_vision.backend.models.replay_vision_admission_budget import ReplayVisionAdmissionBudget
from products.replay_vision.backend.quota import QuotaState, compute_scanner_budget
from products.replay_vision.backend.temporal.activities.call_scanner_provider.provider_activity import (
    call_scanner_provider_activity,
)
from products.replay_vision.backend.temporal.activities.count_in_flight_applies import count_in_flight_applies
from products.replay_vision.backend.temporal.activities.create_observation import create_observation_activity
from products.replay_vision.backend.temporal.activities.upload_video_to_gemini import upload_video_to_gemini_activity
from products.replay_vision.backend.temporal.errors import (
    BILLING_SYNC_PENDING_ERROR_TYPE,
    INELIGIBLE_SESSION_ERROR_TYPE,
    SCANNER_ADMISSION_BUSY_ERROR_TYPE,
    ConsentWithdrawnError,
)
from products.replay_vision.backend.temporal.state import StateActivitiesEnum, generate_state_key
from products.replay_vision.backend.temporal.types import (
    CallScannerProviderInputs,
    CreateObservationInputs,
    CreateObservationOutput,
    ScannerSnapshot,
    UploadVideoToGeminiInputs,
)
from products.replay_vision.backend.tests.helpers import (
    TEST_FREE_CREDITS,
    _make_observation,
    make_scanner,
    seed_scanner_spend,
    snapshot_for,
    unsynced_allowance,
)


def test_scanner_snapshot_loads_rows_with_retired_model_and_provider_ids() -> None:
    snapshot = ScannerSnapshot.load_for(
        uuid.uuid4(),
        {
            "name": "old-scanner",
            "scanner_type": "monitor",
            "scanner_version": 1,
            "model": "gemini-1.0-flash-retired-preview",
            "provider": "hooli",
            "emits_signals": False,
            "scanner_config": {"prompt": "p"},
        },
    )
    assert snapshot.model == "gemini-1.0-flash-retired-preview"
    assert snapshot.provider == "hooli"


@pytest.mark.django_db(transaction=True)
class TestCountInFlightAppliesActivity:
    def test_counts_pending_and_running_rows_per_scanner_and_team(self) -> None:
        scanner = make_scanner()
        sibling = ReplayScanner.objects.create(
            team=scanner.team,
            name="sibling",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        other_team_scanner = make_scanner()  # fresh org+team
        _make_observation(scanner, session_id="s1", status=ObservationStatus.PENDING)
        _make_observation(scanner, session_id="s2", status=ObservationStatus.RUNNING)
        _make_observation(
            scanner, session_id="s3", status=ObservationStatus.SUCCEEDED, completed_at=timezone.now()
        )  # terminal: not counted
        _make_observation(sibling, session_id="s4", status=ObservationStatus.PENDING)  # team only
        _make_observation(other_team_scanner, session_id="s5", status=ObservationStatus.PENDING)  # other team

        result = count_in_flight_applies(scanner.team_id, scanner.id)

        assert result == InFlight(team=3, scanner=2)

    def test_counts_include_enqueued_claims(self) -> None:
        # Missing claims here lets the sweep dispatch on top of an on-demand burst.
        scanner = make_scanner()
        _make_observation(scanner, session_id="s1", status=ObservationStatus.PENDING)
        assert try_claim_enqueue_slot(
            team_id=scanner.team_id,
            scanner_id=scanner.id,
            workflow_id="wf-enqueued",
            team_in_flight_rows=1,
            scanner_in_flight_rows=1,
        )

        result = count_in_flight_applies(scanner.team_id, scanner.id)

        assert result == InFlight(team=2, scanner=2)


@pytest.mark.django_db(transaction=True)
class TestCreateObservationActivity:
    def test_creates_row_in_pending_with_workflow_id_and_snapshot(self) -> None:
        scanner = make_scanner()
        result = create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id="sess-1",
                triggered_by=ObservationTrigger.ON_DEMAND,
                triggered_by_user_id=None,
                workflow_id="wf-xyz",
            )
        )

        assert result.attempt_created_at is not None
        assert result.observation_id is not None
        observation = ReplayObservation.objects.get(id=result.observation_id)
        assert observation.status == ObservationStatus.PENDING
        assert observation.workflow_id == "wf-xyz"
        assert observation.session_id == "sess-1"
        assert observation.triggered_by == ObservationTrigger.ON_DEMAND
        assert observation.scanner_snapshot["name"] == scanner.name
        assert observation.scanner_snapshot["scanner_type"] == str(scanner.scanner_type)
        assert observation.scanner_snapshot["scanner_version"] == scanner.scanner_version
        assert observation.scanner_snapshot["model"] == str(scanner.model)
        assert observation.scanner_snapshot["provider"] == str(scanner.provider)
        assert observation.scanner_snapshot["emits_signals"] == scanner.emits_signals
        assert observation.scanner_snapshot["scanner_config"] == scanner.scanner_config
        # Without these the config-versions history can't explain a sampling- or filter-only bump.
        assert observation.scanner_snapshot["query"] == scanner.query
        assert observation.scanner_snapshot["sampling_rate"] == scanner.sampling_rate
        assert observation.started_at is None  # set when transitioning to running, not here
        assert observation.completed_at is None

    def test_records_the_dispatching_ticks_variant_sampling_rates_on_the_snapshot(self) -> None:
        # The variants readout explains even per-variant counts with these rates; a snapshot built
        # only from the scanner row would silently drop them, since the row never carries them.
        scanner = make_scanner(scanner_type=ScannerType.EXPERIMENT, scanner_config={"prompt": "p", "experiment_id": 42})
        result = create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id="sess-balanced",
                triggered_by=ObservationTrigger.SCHEDULE,
                triggered_by_user_id=None,
                workflow_id="wf-balanced",
                variant_sampling_rates={"control": 0.055, "test": 0.5},
            )
        )

        assert result.observation_id is not None
        observation = ReplayObservation.objects.get(id=result.observation_id)
        assert observation.scanner_snapshot["variant_sampling_rates"] == {"control": 0.055, "test": 0.5}

    @pytest.mark.parametrize(
        "scope, watches_experiment",
        [
            pytest.param(
                {"kind": "experiment", "experiment_id": 42, "variants": ["control", "test"]}, True, id="scoped"
            ),
            pytest.param(None, False, id="no_scope"),
        ],
    )
    def test_records_whether_a_scanner_watches_an_experiment_from_its_scope(
        self, scope: dict | None, watches_experiment: bool
    ) -> None:
        # The workflow gates variant attribution on this flag, and must read it from recorded
        # activity output to stay deterministic across replays. Deriving it from `scanner_type`
        # instead would leave every session of a scope-only scanner unlabeled.
        scanner = make_scanner(scanner_type=ScannerType.SUMMARIZER, scanner_config={"prompt": "p"}, scope=scope)
        result = create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id="sess-scope-only",
                triggered_by=ObservationTrigger.SCHEDULE,
                triggered_by_user_id=None,
                workflow_id="wf-scope-only",
            )
        )

        assert result.watches_experiment is watches_experiment

    def test_decays_enqueue_claim_once_the_row_exists(self) -> None:
        # A claim that never decays holds a phantom cap slot for the full TTL.
        scanner = make_scanner()
        assert try_claim_enqueue_slot(
            team_id=scanner.team_id,
            scanner_id=scanner.id,
            workflow_id="wf-claimed",
            team_in_flight_rows=0,
            scanner_in_flight_rows=0,
        )

        create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id="sess-claimed",
                triggered_by=ObservationTrigger.ON_DEMAND,
                triggered_by_user_id=None,
                workflow_id="wf-claimed",
            )
        )

        # The claim decays: it overlaps its new row for the grace, then expires.
        assert pending_enqueue_claims(scanner.team_id)["team"] == 1
        with patch(
            "products.replay_vision.backend.enqueue_claims.time.time",
            return_value=time.time() + _RELEASE_GRACE_SECONDS + 1,
        ):
            assert pending_enqueue_claims(scanner.team_id)["team"] == 0
            assert pending_enqueue_claims_for_scanner(scanner.id) == 0

    def test_returns_existing_observation_on_unique_conflict(self) -> None:
        scanner = make_scanner()
        existing = _make_observation(scanner, session_id="sess-dup")

        result = create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id="sess-dup",
                triggered_by=ObservationTrigger.ON_DEMAND,
                triggered_by_user_id=None,
                workflow_id="wf-second",
            )
        )

        assert result == CreateObservationOutput(
            observation_id=existing.id,
            scanner_type=ScannerType.MONITOR,
            # The conflict path returns a row the workflow goes on to use, so it answers this for
            # real. Leaving it None would read as "recorded before the field existed" and send the
            # workflow to its scanner-type fallback.
            watches_experiment=False,
        )
        # The original row wasn't touched.
        existing.refresh_from_db()
        assert existing.workflow_id != "wf-second"

    @pytest.mark.parametrize(
        "status, completed_at, expect_reclaimed",
        [
            pytest.param(ObservationStatus.PENDING, None, True, id="own_pending_insert_is_reclaimed"),
            pytest.param(ObservationStatus.FAILED, timezone.now(), False, id="own_terminal_row_is_not_reclaimed"),
        ],
    )
    def test_unique_conflict_with_own_workflow_id(
        self, status: str, completed_at: dt.datetime | None, expect_reclaimed: bool
    ) -> None:
        # A lost-result retry hits the UNIQUE constraint on its own insert; disowning it strands the row in `pending`.
        scanner = make_scanner()
        existing = _make_observation(
            scanner, session_id="sess-retry", workflow_id="wf-retry", status=status, completed_at=completed_at
        )

        result = create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id="sess-retry",
                triggered_by=ObservationTrigger.ON_DEMAND,
                triggered_by_user_id=None,
                workflow_id="wf-retry",
            )
        )

        assert result.observation_id == existing.id
        assert (result.attempt_created_at is not None) is expect_reclaimed

    def test_propagates_non_unique_integrity_errors(self) -> None:
        # FK/CHECK violations must surface as activity failures, not silently fall into the dedup path.
        scanner = make_scanner()
        fk_error = IntegrityError("insert or update on table violates foreign key constraint")
        fk_error.__cause__ = psycopg.errors.ForeignKeyViolation("violation")

        with patch.object(ReplayObservation.objects, "create", side_effect=fk_error):
            with pytest.raises(IntegrityError):
                create_observation_activity(
                    CreateObservationInputs(
                        scanner_id=scanner.id,
                        team_id=scanner.team_id,
                        session_id="sess-fk",
                        triggered_by=ObservationTrigger.ON_DEMAND,
                        triggered_by_user_id=None,
                        workflow_id="wf-fk",
                    )
                )

        assert not ReplayObservation.objects.filter(scanner=scanner, session_id="sess-fk").exists()

    @pytest.mark.parametrize(
        "use_real_scanner_id, team_id_offset",
        [
            pytest.param(False, 0, id="scanner_does_not_exist"),
            pytest.param(True, 999, id="scanner_belongs_to_other_team"),
        ],
    )
    def test_raises_when_scanner_not_found_for_team(self, use_real_scanner_id: bool, team_id_offset: int) -> None:
        scanner = make_scanner()
        scanner_id = scanner.id if use_real_scanner_id else uuid.uuid4()
        team_id = scanner.team_id + team_id_offset

        with pytest.raises(ValueError):
            create_observation_activity(
                CreateObservationInputs(
                    scanner_id=scanner_id,
                    team_id=team_id,
                    session_id="sess-1",
                    triggered_by=ObservationTrigger.ON_DEMAND,
                    triggered_by_user_id=None,
                    workflow_id="wf-1",
                )
            )

    def test_raises_when_user_is_not_in_scanner_organization(self) -> None:
        scanner = make_scanner()
        outsider_org = Organization.objects.create(name="other-org")
        outsider = User.objects.create_and_join(organization=outsider_org, email="x@x.com", password=None)

        with pytest.raises(ValueError, match="not a member"):
            create_observation_activity(
                CreateObservationInputs(
                    scanner_id=scanner.id,
                    team_id=scanner.team_id,
                    session_id="sess-1",
                    triggered_by=ObservationTrigger.ON_DEMAND,
                    triggered_by_user_id=outsider.id,
                    workflow_id="wf-1",
                )
            )

    def test_accepts_user_in_scanner_organization(self) -> None:
        scanner = make_scanner()
        member = User.objects.create_and_join(organization=scanner.team.organization, email="m@m.com", password=None)

        result = create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id="sess-1",
                triggered_by=ObservationTrigger.ON_DEMAND,
                triggered_by_user_id=member.id,
                workflow_id="wf-1",
            )
        )
        assert result.attempt_created_at is not None

    def test_skips_insert_when_monthly_quota_exhausted(self) -> None:
        scanner = make_scanner()
        with patch(
            "products.replay_vision.backend.temporal.activities.create_observation.quota_state_for_cap"
        ) as mock_snapshot:
            mock_snapshot.return_value = QuotaState(
                credit_limit=5,
                credits_used=5,
                period_start=dt.datetime.now(dt.UTC),
                period_end=dt.datetime.now(dt.UTC),
            )
            result = create_observation_activity(
                CreateObservationInputs(
                    scanner_id=scanner.id,
                    team_id=scanner.team_id,
                    session_id="sess-quota",
                    triggered_by=ObservationTrigger.SCHEDULE,
                    triggered_by_user_id=None,
                    workflow_id="wf-quota",
                )
            )
        assert result == CreateObservationOutput(observation_id=None, scanner_type=scanner.scanner_type)
        assert not ReplayObservation.objects.filter(scanner=scanner, session_id="sess-quota").exists()

    def test_retries_instead_of_skipping_while_billing_has_not_synced_the_org(self) -> None:
        scanner = make_scanner()
        scanner.team.organization.usage = None
        scanner.team.organization.save()

        with patch.object(quota, "UNSYNCED_ALLOWANCE", None), pytest.raises(ApplicationError) as raised:
            create_observation_activity(
                CreateObservationInputs(
                    scanner_id=scanner.id,
                    team_id=scanner.team_id,
                    session_id="sess-unsynced",
                    triggered_by=ObservationTrigger.SCHEDULE,
                    triggered_by_user_id=None,
                    workflow_id="wf-unsynced",
                )
            )

        assert raised.value.type == BILLING_SYNC_PENDING_ERROR_TYPE
        assert not raised.value.non_retryable
        assert not ReplayObservation.objects.filter(scanner=scanner, session_id="sess-unsynced").exists()

    def test_retry_reclaims_its_own_pending_row_while_billing_has_not_synced_the_org(self) -> None:
        scanner = make_scanner()
        existing = _make_observation(
            scanner, session_id="sess-unsynced", workflow_id="wf-unsynced", status=ObservationStatus.PENDING
        )
        scanner.team.organization.usage = None
        scanner.team.organization.save()

        with patch.object(quota, "UNSYNCED_ALLOWANCE", None):
            result = create_observation_activity(
                CreateObservationInputs(
                    scanner_id=scanner.id,
                    team_id=scanner.team_id,
                    session_id="sess-unsynced",
                    triggered_by=ObservationTrigger.SCHEDULE,
                    triggered_by_user_id=None,
                    workflow_id="wf-unsynced",
                )
            )

        assert result.observation_id == existing.id
        assert result.attempt_created_at is not None

    def test_skips_insert_when_ai_data_processing_not_approved(self) -> None:
        scanner = make_scanner()
        org = scanner.team.organization
        org.is_ai_data_processing_approved = False
        org.save()

        result = create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id="sess-no-consent",
                triggered_by=ObservationTrigger.SCHEDULE,
                triggered_by_user_id=None,
                workflow_id="wf-no-consent",
            )
        )
        assert result == CreateObservationOutput(observation_id=None, scanner_type=scanner.scanner_type)
        assert not ReplayObservation.objects.filter(scanner=scanner, session_id="sess-no-consent").exists()

    @parameterized.expand(
        [
            # Billing allows far more spend, so only the free credits stop the scanner.
            ("free_credits_bind", 1_000_000, TEST_FREE_CREDITS, "free_credits"),
            # The org's own limit sits below the free credits, so it is the org that is out.
            ("org_limit_binds", 1_000, 1_000, "quota"),
        ]
    )
    def test_free_only_refusal_names_what_stopped_it(
        self, _name: str, org_limit: int, spent: int, expected_reason: str
    ) -> None:
        scanner = make_scanner(free_only=True)
        seed_scanner_spend(make_scanner(team=scanner.team, name="spender"), spent)
        with (
            unsynced_allowance(credit_limit=org_limit),
            patch(
                "products.replay_vision.backend.temporal.activities.create_observation.posthoganalytics.capture"
            ) as capture,
        ):
            assert self._admit(scanner, "sess-free").attempt_created_at is None
        assert [c.kwargs["properties"]["reason"] for c in capture.call_args_list] == [expected_reason]

    @parameterized.expand(
        [
            ("quota", 5, 5),
            ("consent", None, None),
        ]
    )
    def test_blocked_scan_emits_one_event_per_scanner_and_reason(
        self, reason: str, expected_credit_limit: int | None, expected_credits_used: int | None
    ) -> None:
        # A refused scan writes no observation row, so this event is the only thing that can count it.
        scanner = make_scanner()
        sibling = make_scanner(team=scanner.team, name="sibling")
        if reason == "consent":
            org = scanner.team.organization
            org.is_ai_data_processing_approved = False
            org.save()

        # Both gates would refuse, so the consent case reporting no credit figures is what proves
        # consent is checked first.
        with (
            patch(
                "products.replay_vision.backend.temporal.activities.create_observation.quota_state_for_cap",
                return_value=QuotaState(
                    credit_limit=5,
                    credits_used=5,
                    period_start=dt.datetime.now(dt.UTC),
                    period_end=dt.datetime.now(dt.UTC),
                ),
            ),
            patch(
                "products.replay_vision.backend.temporal.activities.create_observation.posthoganalytics.capture"
            ) as capture,
        ):
            for session_id in ("sess-a", "sess-b"):
                assert self._admit(scanner, session_id).attempt_created_at is None
            assert self._admit(sibling, "sess-c").attempt_created_at is None
            # Flip consent so the same scanner is now refused for the other reason, which the dedup
            # key holds separately.
            org = scanner.team.organization
            org.is_ai_data_processing_approved = reason == "consent"
            org.save()
            assert self._admit(scanner, "sess-d").attempt_created_at is None

        emitted = [
            (c.kwargs["properties"]["scanner_id"], c.kwargs["properties"]["reason"]) for c in capture.call_args_list
        ]
        # Two sessions on one scanner share an event; another scanner, or another reason, reports on
        # its own.
        assert emitted == [
            (str(scanner.id), reason),
            (str(sibling.id), reason),
            (str(scanner.id), "quota" if reason == "consent" else "consent"),
        ]
        kwargs = capture.call_args_list[0].kwargs
        assert kwargs["event"] == "replay_vision_scan_blocked"
        assert kwargs["distinct_id"] == f"replay-vision:{scanner.team_id}"
        properties = kwargs["properties"]
        assert properties["reason"] == reason
        assert properties["scanner_type"] == "monitor"
        # The enum's value, not its repr: a dashboard filters on the string the event carries.
        assert properties["triggered_by"] == "schedule"
        assert properties["credit_limit"] == expected_credit_limit
        assert properties["credits_used"] == expected_credits_used
        assert properties["team_id"] == scanner.team_id
        assert properties["organization_id"] == str(scanner.team.organization_id)
        assert kwargs["groups"]["project"] == str(scanner.team.uuid)

    def test_blocked_scan_settles_and_stays_quiet_when_the_dedup_store_fails(self) -> None:
        # The scan is already refused, so a Redis outage must neither fail the activity into a retry
        # that reaches the same decision, nor emit the per-session flood the dedup gate exists to stop.
        scanner = make_scanner()
        org = scanner.team.organization
        org.is_ai_data_processing_approved = False
        org.save()

        with (
            patch(
                "products.replay_vision.backend.temporal.activities.create_observation.redis.get_client",
                side_effect=RuntimeError("redis unreachable"),
            ),
            patch(
                "products.replay_vision.backend.temporal.activities.create_observation.posthoganalytics.capture"
            ) as capture,
        ):
            result = self._admit(scanner, "sess-redis-down")

        assert result == CreateObservationOutput(observation_id=None, scanner_type=scanner.scanner_type)
        capture.assert_not_called()

    @parameterized.expand(
        [
            (None, 0, True),
            (None, 10_000, True),
            (100, 0, True),
            (100, 80, True),
            (100, 90, False),
            (100, 100, False),
            (15, 0, True),
            (14, 0, False),
        ]
    )
    def test_scanner_credit_limit_gates_observation_creation(
        self, limit: int | None, already_spent_credits: int, expect_created: bool
    ) -> None:
        scanner = make_scanner(credit_limit=limit)
        seed_scanner_spend(scanner, already_spent_credits)

        # This test isolates the scanner gate; keep the unsynced-org fallback quota out of the way.
        with unsynced_allowance(credit_limit=1_000_000):
            result = create_observation_activity(
                CreateObservationInputs(
                    scanner_id=scanner.id,
                    team_id=scanner.team_id,
                    session_id="sess-scanner-limit",
                    triggered_by=ObservationTrigger.SCHEDULE,
                    triggered_by_user_id=None,
                    workflow_id="wf-scanner-limit",
                )
            )

        assert (result.attempt_created_at is not None) is expect_created
        exists = ReplayObservation.objects.filter(scanner=scanner, session_id="sess-scanner-limit").exists()
        assert exists is expect_created

    def _admit(self, scanner: ReplayScanner, session_id: str) -> CreateObservationOutput:
        return create_observation_activity(
            CreateObservationInputs(
                scanner_id=scanner.id,
                team_id=scanner.team_id,
                session_id=session_id,
                triggered_by=ObservationTrigger.SCHEDULE,
                triggered_by_user_id=None,
                workflow_id=f"wf-{session_id}",
            )
        )

    def test_fresh_admission_cache_admits_without_running_the_budget_aggregates(self) -> None:
        # The fast path is the point of the cache: an admission inside the TTL must not re-run
        # compute_scanner_budget, or every capped admission pays the aggregate queries again.
        scanner = make_scanner(credit_limit=1_000)
        with unsynced_allowance(credit_limit=1_000_000):
            assert self._admit(scanner, "sess-cache-warmup").attempt_created_at is not None
            with patch(
                "products.replay_vision.backend.temporal.activities.create_observation.compute_scanner_budget",
                side_effect=AssertionError("aggregates ran on a fresh cache"),
            ):
                assert self._admit(scanner, "sess-cache-fast").attempt_created_at is not None

    def _waiting_on_a_lock(self) -> int:
        with connections["default"].cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            return cursor.fetchone()[0]

    def _admit_in_thread(self, scanner: ReplayScanner, session_id: str, results: dict[str, bool]) -> threading.Thread:
        def admit() -> None:
            try:
                results[session_id] = self._admit(scanner, session_id).attempt_created_at is not None
            finally:
                connections.close_all()

        thread = threading.Thread(target=admit)
        thread.start()
        return thread

    def test_warm_admission_waits_for_an_edit_that_lowers_the_limit(self) -> None:
        # An owner's save holds the scanner row while it lowers the limit, and an admission must decide on the new limit.
        credits = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH.value)
        scanner = make_scanner(credit_limit=credits * 10)
        edit_done = threading.Event()
        release_edit = threading.Event()
        results: dict[str, bool] = {}

        def lower_the_limit() -> None:
            try:
                with transaction.atomic():
                    ReplayScanner.all_origins.select_for_update().filter(pk=scanner.pk).update(credit_limit=credits)
                    edit_done.set()
                    release_edit.wait(timeout=30)
            finally:
                connections.close_all()

        with unsynced_allowance(credit_limit=1_000_000):
            assert self._admit(scanner, "sess-edit-warmup").attempt_created_at is not None
            editor = threading.Thread(target=lower_the_limit)
            editor.start()
            assert edit_done.wait(timeout=30)
            admission = self._admit_in_thread(scanner, "sess-edit-racer", results)
            try:
                wait_until(lambda: not admission.is_alive() or self._waiting_on_a_lock() > 0)
            finally:
                release_edit.set()
                editor.join(timeout=30)
                admission.join(timeout=30)
        assert results == {"sess-edit-racer": False}

    def test_admissions_queued_on_a_cold_cache_refresh_it_once(self) -> None:
        # Waiters behind the first refresh must reuse its result rather than each re-running the spend aggregates.
        scanner = make_scanner(credit_limit=1_000)
        lock_taken = threading.Event()
        release_lock = threading.Event()
        results: dict[str, bool] = {}

        def hold_scanner_lock() -> None:
            try:
                with transaction.atomic():
                    ReplayScanner.all_origins.select_for_update(no_key=True).filter(pk=scanner.pk).first()
                    lock_taken.set()
                    release_lock.wait(timeout=30)
            finally:
                connections.close_all()

        with (
            unsynced_allowance(credit_limit=1_000_000),
            patch(
                "products.replay_vision.backend.temporal.activities.create_observation.compute_scanner_budget",
                wraps=compute_scanner_budget,
            ) as aggregates,
        ):
            holder = threading.Thread(target=hold_scanner_lock)
            holder.start()
            assert lock_taken.wait(timeout=30)
            waiters = [self._admit_in_thread(scanner, f"sess-cold-{i}", results) for i in range(3)]
            try:
                wait_until(lambda: self._waiting_on_a_lock() >= 3)
            finally:
                release_lock.set()
                holder.join(timeout=30)
                for waiter in waiters:
                    waiter.join(timeout=30)
        assert results == {"sess-cold-0": True, "sess-cold-1": True, "sess-cold-2": True}
        assert aggregates.call_count == 1

    @parameterized.expand(
        [
            ("at_the_limit", 1, 1, False),
            ("limit_lowered_on_a_warm_cache", 10, 1, False),
            ("limit_raised_on_a_warm_cache", 1, 10, True),
        ]
    )
    def test_warm_cache_admission_follows_the_live_limit(
        self, _name: str, initial_observations: int, final_observations: int, expect_created: bool
    ) -> None:
        # The first admission's cached spend must refuse the second, not just the next refresh; a lowered
        # limit must refuse while the budget row still holds the old one, and a raised one must refresh it.
        credits = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH.value)
        scanner = make_scanner(credit_limit=credits * initial_observations)
        with unsynced_allowance(credit_limit=1_000_000):
            assert self._admit(scanner, "sess-warm-a").attempt_created_at is not None
            ReplayScanner.all_origins.filter(pk=scanner.pk).update(credit_limit=credits * final_observations)
            assert (self._admit(scanner, "sess-warm-b").attempt_created_at is not None) is expect_created
        pending = ReplayObservation.objects.filter(scanner=scanner, status=ObservationStatus.PENDING).count()
        assert pending == (2 if expect_created else 1)
        assert (
            ReplayVisionAdmissionBudget.objects.get(scanner_id=scanner.pk).credit_limit == credits * final_observations
        )

    @time_machine.travel("2026-06-15T12:00:00Z", tick=False)
    def test_admission_cache_from_a_previous_period_does_not_decide_a_new_period(self) -> None:
        # A row from another period must not decide: here it has room while this period's spend is at the limit.
        credits = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH.value)
        scanner = make_scanner(credit_limit=credits)
        seed_scanner_spend(scanner, credits)
        ReplayVisionAdmissionBudget.objects.create(
            scanner=scanner,
            organization_id=scanner.team.organization_id,
            credit_limit=credits,
            credits_used=0,
            credits_since_refresh=0,
            refreshed_at=timezone.now(),
            period_start=timezone.now() - dt.timedelta(days=400),
        )
        with unsynced_allowance(credit_limit=1_000_000):
            assert self._admit(scanner, "sess-rollover").attempt_created_at is None

    def test_failed_insert_refunds_its_cached_admission(self) -> None:
        # The cached counter must stay transactional with the insert: an increment that survived a
        # rolled-back insert would make a cap that fits one observation refuse the retry forever.
        credits = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH.value)
        scanner = make_scanner(credit_limit=credits)
        with unsynced_allowance(credit_limit=1_000_000):
            with (
                patch.object(ReplayObservation.objects, "create", side_effect=RuntimeError("insert failed")),
                pytest.raises(RuntimeError),
            ):
                self._admit(scanner, "sess-refund")
            assert self._admit(scanner, "sess-refund").attempt_created_at is not None

    def test_concurrent_admissions_cannot_exceed_scanner_credit_limit(self) -> None:
        # Two applies for different sessions race with a cap that fits exactly one observation. Without the
        # per-scanner lock both read a used=0 budget, both pass, and both reserve a PENDING row (overshoot).
        credits = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH.value)
        scanner = make_scanner(credit_limit=credits)
        barrier = threading.Barrier(2)
        created: dict[str, bool] = {}

        def admit(session_id: str) -> None:
            barrier.wait()
            try:
                created[session_id] = (
                    create_observation_activity(
                        CreateObservationInputs(
                            scanner_id=scanner.id,
                            team_id=scanner.team_id,
                            session_id=session_id,
                            triggered_by=ObservationTrigger.SCHEDULE,
                            triggered_by_user_id=None,
                            workflow_id=f"wf-{session_id}",
                        )
                    ).attempt_created_at
                    is not None
                )
            except ApplicationError as e:
                if e.type != SCANNER_ADMISSION_BUSY_ERROR_TYPE:
                    raise
                # The lock timeout refused the loser; in production Temporal retries it and the
                # re-run reads the winner's spend. Either way the cap held: nothing was admitted.
                created[session_id] = False
            finally:
                # Dropping the worker's own connection avoids stranding its lock transaction past teardown.
                connections.close_all()

        threads = [threading.Thread(target=admit, args=(s,)) for s in ("race-a", "race-b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            # A lock regression must fail the test, not hang the suite.
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)

        assert sorted(created.values()) == [False, True]
        assert ReplayObservation.objects.filter(scanner=scanner, status=ObservationStatus.PENDING).count() == 1

    def test_concurrent_admissions_for_an_uncapped_scanner_both_succeed(self) -> None:
        # The admission lock is capped-only: two uncapped applies must not serialize or skip.
        scanner = make_scanner(credit_limit=None)
        barrier = threading.Barrier(2)
        created: dict[str, bool] = {}

        def admit(session_id: str) -> None:
            barrier.wait()
            try:
                created[session_id] = (
                    create_observation_activity(
                        CreateObservationInputs(
                            scanner_id=scanner.id,
                            team_id=scanner.team_id,
                            session_id=session_id,
                            triggered_by=ObservationTrigger.SCHEDULE,
                            triggered_by_user_id=None,
                            workflow_id=f"wf-{session_id}",
                        )
                    ).attempt_created_at
                    is not None
                )
            finally:
                connections.close_all()

        threads = [threading.Thread(target=admit, args=(s,)) for s in ("free-a", "free-b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)

        assert sorted(created.values()) == [True, True]
        assert ReplayObservation.objects.filter(scanner=scanner, status=ObservationStatus.PENDING).count() == 2

    def test_contended_admission_fails_fast_as_retryable_busy_and_keeps_its_claim(self) -> None:
        # A held scanner row must map to a retryable ScannerAdmissionBusy, not surface as a raw
        # OperationalError (which nothing marks retryable-by-design) — and the enqueue claim must
        # survive so the in-flight caps keep counting the retrying apply.
        scanner = make_scanner(credit_limit=100)
        lock_taken = threading.Event()
        release_lock = threading.Event()

        def hold_scanner_lock() -> None:
            try:
                with transaction.atomic():
                    ReplayScanner.all_origins.select_for_update().filter(pk=scanner.pk).first()
                    lock_taken.set()
                    release_lock.wait(timeout=30)
            finally:
                connections.close_all()

        holder = threading.Thread(target=hold_scanner_lock)
        holder.start()
        assert lock_taken.wait(timeout=30)
        try:
            with (
                patch(
                    "products.replay_vision.backend.temporal.activities.create_observation.release_enqueue_claim"
                ) as release,
                pytest.raises(ApplicationError) as err,
            ):
                create_observation_activity(
                    CreateObservationInputs(
                        scanner_id=scanner.id,
                        team_id=scanner.team_id,
                        session_id="sess-busy",
                        triggered_by=ObservationTrigger.SCHEDULE,
                        triggered_by_user_id=None,
                        workflow_id="wf-busy",
                    )
                )
        finally:
            release_lock.set()
            holder.join(timeout=30)

        assert err.value.type == SCANNER_ADMISSION_BUSY_ERROR_TYPE
        assert err.value.non_retryable is False
        release.assert_not_called()
        assert not ReplayObservation.objects.filter(scanner=scanner, session_id="sess-busy").exists()

    def test_non_lock_operational_error_propagates_and_releases_the_claim(self) -> None:
        # The busy guard keys on LockNotAvailable alone: a statement timeout must still fail the
        # attempt as an OperationalError (and give the claim back), not masquerade as retry-forever busy.
        scanner = make_scanner(credit_limit=100)
        error = OperationalError("canceling statement due to statement timeout")
        error.__cause__ = psycopg.errors.QueryCanceled()

        with (
            patch(
                "products.replay_vision.backend.temporal.activities.create_observation.compute_scanner_budget",
                side_effect=error,
            ),
            patch(
                "products.replay_vision.backend.temporal.activities.create_observation.release_enqueue_claim"
            ) as release,
            pytest.raises(OperationalError),
        ):
            create_observation_activity(
                CreateObservationInputs(
                    scanner_id=scanner.id,
                    team_id=scanner.team_id,
                    session_id="sess-timeout",
                    triggered_by=ObservationTrigger.SCHEDULE,
                    triggered_by_user_id=None,
                    workflow_id="wf-timeout",
                )
            )
        release.assert_called_once()

    def test_concurrent_admissions_for_two_capped_scanners_do_not_serialize_each_other(self) -> None:
        # Two capped scanners on one team must both admit their own observation, with no cross-scanner budget bleed.
        credits = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH.value)
        scanner_a = make_scanner(credit_limit=credits)
        scanner_b = ReplayScanner.objects.create(
            team=scanner_a.team,
            name="capped-sibling",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
            credit_limit=credits,
        )
        barrier = threading.Barrier(2)
        created: dict[str, bool] = {}

        def admit(scanner: ReplayScanner, session_id: str) -> None:
            barrier.wait()
            try:
                created[session_id] = (
                    create_observation_activity(
                        CreateObservationInputs(
                            scanner_id=scanner.id,
                            team_id=scanner.team_id,
                            session_id=session_id,
                            triggered_by=ObservationTrigger.SCHEDULE,
                            triggered_by_user_id=None,
                            workflow_id=f"wf-{session_id}",
                        )
                    ).attempt_created_at
                    is not None
                )
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=admit, args=(scanner_a, "sibling-a")),
            threading.Thread(target=admit, args=(scanner_b, "sibling-b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)

        assert created == {"sibling-a": True, "sibling-b": True}

    @parameterized.expand([("uncapped", None, False), ("capped", 1_000, False), ("free_only", None, True)])
    def test_concurrent_admissions_across_scanners_cannot_exceed_org_credit_limit(
        self, _name: str, scanner_limit: int | None, free_only: bool
    ) -> None:
        # Without the org-level admission, both pass the unlocked quota read and bill past the limit.
        credits = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH.value)
        scanner_a = make_scanner(credit_limit=scanner_limit, free_only=free_only)
        scanner_b = make_scanner(
            team=scanner_a.team, name="org-sibling", credit_limit=scanner_limit, free_only=free_only
        )
        # Free-only scanners race for the last free credits while billing still allows far more spend.
        org_limit = credits
        if free_only:
            seed_scanner_spend(make_scanner(team=scanner_a.team, name="spender"), TEST_FREE_CREDITS - credits)
            org_limit = 1_000_000
        barrier = threading.Barrier(2)
        created: dict[str, bool] = {}

        def admit(scanner: ReplayScanner, session_id: str) -> None:
            barrier.wait()
            try:
                created[session_id] = self._admit(scanner, session_id).attempt_created_at is not None
            except ApplicationError as e:
                if e.type != SCANNER_ADMISSION_BUSY_ERROR_TYPE:
                    raise
                created[session_id] = False
            finally:
                connections.close_all()

        with unsynced_allowance(credit_limit=org_limit):
            threads = [
                threading.Thread(target=admit, args=(scanner_a, "org-race-a")),
                threading.Thread(target=admit, args=(scanner_b, "org-race-b")),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)

        assert sorted(created.values()) == [False, True]
        assert ReplayObservation.objects.filter(team=scanner_a.team, status=ObservationStatus.PENDING).count() == 1

    @parameterized.expand(
        [
            ("failed", ObservationStatus.FAILED, True),
            ("ineligible", ObservationStatus.INELIGIBLE, True),
            ("succeeded", ObservationStatus.SUCCEEDED, False),
        ]
    )
    def test_a_retry_retakes_a_finished_row_in_place(
        self, _name: str, seeded_status: str, expect_retaken: bool
    ) -> None:
        scanner = make_scanner()
        existing = ReplayObservation.objects.create(
            scanner=scanner,
            team=scanner.team,
            session_id="sess-retake",
            status=seeded_status,
            error_reason="provider_transient:Timed out.",
            started_at=timezone.now(),
            workflow_id="wf-old",
            scanner_snapshot=snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
            completed_at=timezone.now(),
        )
        ReplayObservationLabel.objects.create(observation=existing, team=scanner.team, is_correct=False)
        viewer = User.objects.create(email="retake-viewer@example.com")
        ReplayObservationView.objects.for_team(scanner.team_id).create(
            observation=existing, team=scanner.team, user=viewer
        )
        stash = get_client(settings.REPLAY_VISION_REDIS_URL)
        events_key = generate_state_key(StateActivitiesEnum.SESSION_EVENTS, str(existing.id))
        stash.set(events_key, b"stale")

        with unsynced_allowance(credit_limit=1_000_000):
            result = create_observation_activity(
                CreateObservationInputs(
                    scanner_id=scanner.id,
                    team_id=scanner.team_id,
                    session_id="sess-retake",
                    triggered_by=ObservationTrigger.RETRY,
                    triggered_by_user_id=None,
                    workflow_id="wf-new",
                )
            )

        assert (result.attempt_created_at is not None) is expect_retaken
        assert result.observation_id == existing.id
        existing.refresh_from_db()
        assert existing.status == (ObservationStatus.PENDING if expect_retaken else seeded_status)
        # The workflow fences its later writes with this, so it must name the retaken attempt.
        assert (result.attempt_created_at == existing.created_at) is expect_retaken
        # The failed attempt's error would otherwise still show once the re-run succeeds.
        assert (existing.error_reason == "") is expect_retaken
        assert (existing.started_at is None) is expect_retaken
        # The failed attempt's rating would otherwise read as a verdict on the new result.
        assert ReplayObservationLabel.objects.filter(observation_id=existing.id).exists() is not expect_retaken
        # A view of the failed attempt would otherwise mark the new result as already seen.
        assert (
            ReplayObservationView.objects.unscoped().filter(observation_id=existing.id).exists() is not expect_retaken
        )
        # The fetch step skips a stashed key, so the failed attempt's events would be scanned again.
        assert bool(stash.exists(events_key)) is not expect_retaken
        stash.delete(events_key)

    @parameterized.expand([("scanner_cap", True), ("org_limit", False)])
    def test_retry_near_the_cap_reclaims_its_own_pending_row(self, _name: str, scanner_capped: bool) -> None:
        # A Temporal retry whose first attempt committed the insert but lost the result must get its
        # row back: that row's own reservation fills the budget, so a plain refusal would strand it
        # PENDING forever while the workflow gives up.
        credits = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH.value)
        scanner = make_scanner(credit_limit=credits if scanner_capped else None)
        inputs = CreateObservationInputs(
            scanner_id=scanner.id,
            team_id=scanner.team_id,
            session_id="sess-retry",
            triggered_by=ObservationTrigger.SCHEDULE,
            triggered_by_user_id=None,
            workflow_id="wf-retry",
        )
        with unsynced_allowance(credit_limit=1_000_000 if scanner_capped else credits):
            first_attempt = create_observation_activity(inputs)
            assert first_attempt.attempt_created_at is not None
            second_attempt = create_observation_activity(inputs)

        assert second_attempt.observation_id == first_attempt.observation_id
        assert second_attempt.attempt_created_at is not None
        assert ReplayObservation.objects.filter(scanner=scanner).count() == 1


@pytest.mark.django_db(transaction=True)
class TestEgressConsentRecheck:
    """Consent is re-checked at each external-data egress step. Revoking it after an observation is created
    must still abort before any recording bytes reach Gemini — creation-time gating alone leaves in-flight scans."""

    @staticmethod
    def _team_without_consent() -> Team:
        org = Organization.objects.create(name="no-consent-org", is_ai_data_processing_approved=False)
        return Team.objects.create(organization=org, name="no-consent-team")

    @pytest.mark.asyncio
    async def test_upload_aborts_before_touching_gemini_when_consent_withdrawn(self) -> None:
        team = await sync_to_async(self._team_without_consent)()
        # The activity derives the team from the asset row (no team_id in the payload), so it must exist.
        asset = await ExportedAsset.objects.acreate(team=team, export_format="video/mp4")
        with patch("products.replay_vision.backend.gemini_client.build_gemini_client") as mock_client:
            with pytest.raises(ConsentWithdrawnError) as exc_info:
                await ActivityEnvironment().run(
                    upload_video_to_gemini_activity,
                    UploadVideoToGeminiInputs(asset_id=asset.id),
                )
        mock_client.assert_not_called()
        assert exc_info.value.non_retryable is True
        assert exc_info.value.type == INELIGIBLE_SESSION_ERROR_TYPE
        assert exc_info.value.details == ("no_ai_consent",)

    @pytest.mark.asyncio
    async def test_provider_aborts_before_generation_when_consent_withdrawn(self) -> None:
        team = await sync_to_async(self._team_without_consent)()
        with patch(
            "products.replay_vision.backend.temporal.activities.call_scanner_provider.mission._run_mission"
        ) as mock_run_mission:
            with pytest.raises(ConsentWithdrawnError) as exc_info:
                await ActivityEnvironment().run(
                    call_scanner_provider_activity,
                    CallScannerProviderInputs(
                        team_id=team.id,
                        observation_id=uuid.uuid4(),
                        exported_asset_id=1,
                        file_uri="gemini://files/x",
                        mime_type="video/mp4",
                    ),
                )
        mock_run_mission.assert_not_called()
        assert exc_info.value.non_retryable is True
        assert exc_info.value.type == INELIGIBLE_SESSION_ERROR_TYPE
        assert exc_info.value.details == ("no_ai_consent",)
