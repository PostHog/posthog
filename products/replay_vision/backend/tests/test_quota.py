import uuid
from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.date_util import start_of_month
from posthog.models import Organization, Team

from products.replay_vision.backend import quota
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.facade.contracts import UnreportedSpend
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_usage import ReplayObservationUsage
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerType
from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.quota import (
    BillingPeriod,
    ScannerBudget,
    _current_period_bounds,
    _parse_org_credit_limit_overrides,
    compute_quota_snapshot,
    compute_scanner_budget,
    compute_scanner_budgets,
    spend_projection,
)
from products.replay_vision.backend.tests.helpers import (
    TEST_FREE_CREDITS,
    seed_scanner_spend,
    snapshot_for as _snapshot_for,
    unsynced_allowance,
)

_ORG_ID = "01234567-89ab-cdef-0123-456789abcdef"


class _VisionQuotaTestCase(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.scanner = ReplayScanner.objects.create(
            team=self.team,
            name="quota-test-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )

    def _make_observation(
        self,
        *,
        status: ObservationStatus,
        completed_at: datetime | None = None,
        created_at: datetime | None = None,
    ) -> ReplayObservation:
        observation = ReplayObservation.objects.create(
            scanner=self.scanner,
            team=self.team,
            session_id=f"sess-{ReplayObservation.objects.count()}",
            status=status,
            scanner_snapshot=_snapshot_for(self.scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
            completed_at=completed_at,
        )
        if created_at is not None:
            ReplayObservation.objects.filter(pk=observation.pk).update(created_at=created_at)
            observation.refresh_from_db()
        if status == ObservationStatus.SUCCEEDED:
            # Mirror production: a succeeded observation has a usage receipt, which is what quota counts.
            self._make_receipt(observation)
        return observation

    @staticmethod
    def _make_receipt(observation: ReplayObservation) -> None:
        # Mirror production: the receipt freezes the snapshot model and its credit price.
        model = observation.scanner_snapshot.get("model", "")
        receipt, _ = ReplayObservationUsage.objects.get_or_create(
            observation_id=observation.id,
            defaults={
                "organization_id": observation.team.organization_id,
                "team_id": observation.team_id,
                "scanner_id": observation.scanner_id,
                "observation_created_at": observation.created_at,
                "model": model,
                "credits": observation_credits_for_model(model),
            },
        )
        # The receipt is written when the observation completes.
        if observation.completed_at is not None:
            ReplayObservationUsage.objects.filter(pk=receipt.pk).update(created_at=observation.completed_at)


class TestComputeQuotaSnapshot(_VisionQuotaTestCase):
    @parameterized.expand(
        [
            (ObservationStatus.SUCCEEDED, ScannerModel.GEMINI_3_5_FLASH_LITE, 2),
            (ObservationStatus.SUCCEEDED, ScannerModel.GEMINI_3_8_FLASH, 15),
            (ObservationStatus.PENDING, ScannerModel.GEMINI_3_5_FLASH_LITE, 2),
            (ObservationStatus.RUNNING, ScannerModel.GEMINI_3_8_FLASH, 15),
            (ObservationStatus.FAILED, ScannerModel.GEMINI_3_8_FLASH, 0),
            (ObservationStatus.INELIGIBLE, ScannerModel.GEMINI_3_8_FLASH, 0),
        ]
    )
    def test_credits_priced_by_model_for_succeeded_and_in_flight(
        self, status: ObservationStatus, model: ScannerModel, expected_credits: int
    ) -> None:
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(model=model)
        self.scanner.refresh_from_db()
        self._make_observation(
            status=status,
            completed_at=timezone.now()
            if status != ObservationStatus.PENDING and status != ObservationStatus.RUNNING
            else None,
        )
        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == expected_credits

    @parameterized.expand(
        [
            ("settled_last_month", ObservationStatus.SUCCEEDED, True, 0),
            # Billing buckets a receipt by write time, so one that settles after rollover is this month's spend.
            ("started_last_month_settled_this_month", ObservationStatus.SUCCEEDED, False, 15),
            ("started_last_month_still_running", ObservationStatus.RUNNING, False, 15),
        ]
    )
    def test_counts_spend_in_the_period_its_receipt_lands_in(
        self, _name: str, status: ObservationStatus, completed_last_month: bool, expected_credits: int
    ) -> None:
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(model=ScannerModel.GEMINI_3_8_FLASH)
        self.scanner.refresh_from_db()
        last_month = (datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)) - timedelta(days=1)
        completed_at = (
            None if status == ObservationStatus.RUNNING else (last_month if completed_last_month else timezone.now())
        )
        self._make_observation(status=status, completed_at=completed_at, created_at=last_month)
        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == expected_credits

    def test_period_bounds_are_first_of_month_utc(self) -> None:
        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.state.period_start.day == 1
        assert snapshot.state.period_start.tzinfo == UTC
        assert snapshot.state.period_end.day == 1
        assert snapshot.state.period_end > snapshot.state.period_start

    def test_december_rollover_advances_year(self) -> None:
        with patch("products.replay_vision.backend.quota.datetime", wraps=datetime) as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 12, 15, 10, tzinfo=UTC)
            snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.state.period_start == datetime(2026, 12, 1, tzinfo=UTC)
        assert snapshot.state.period_end == datetime(2027, 1, 1, tzinfo=UTC)

    def test_observations_at_period_boundaries(self) -> None:
        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        last_moment = snapshot.state.period_end - timedelta(microseconds=1)
        self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=last_moment, created_at=last_moment)
        self._make_observation(
            status=ObservationStatus.SUCCEEDED,
            completed_at=snapshot.state.period_end,
            created_at=snapshot.state.period_end,
        )
        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == 15

    def test_other_orgs_observations_not_counted(self) -> None:
        other_org = Organization.objects.create(name="other-org")
        other_team = Team.objects.create(organization=other_org, name="other-team")
        other_scanner = ReplayScanner.objects.create(
            team=other_team,
            name="other-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        other_obs = ReplayObservation.objects.create(
            scanner=other_scanner,
            team=other_team,
            session_id="other-sess",
            status=ObservationStatus.SUCCEEDED,
            scanner_snapshot=_snapshot_for(other_scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
            completed_at=timezone.now(),
        )
        self._make_receipt(other_obs)

        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.state.credits_used == 0

    def test_exhausted_when_usage_meets_quota(self) -> None:
        with unsynced_allowance(credit_limit=30):
            self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
            self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())

            snapshot = compute_quota_snapshot(organization_id=self.organization.id)

            assert snapshot.state.credits_used == 30
            assert snapshot.state.exhausted is True
            assert snapshot.state.remaining == 0

    def test_deleting_scanner_does_not_refund_spent_usage(self) -> None:
        # Deleting a scanner cascade-deletes its observations, but the usage they spent must not be refunded.
        for _ in range(3):
            self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == 45

        self.scanner.delete()

        assert ReplayObservation.objects.filter(team=self.team).count() == 0  # observations cascade-deleted
        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == 45  # receipts survive

    def test_deleting_observation_does_not_refund_spent_usage(self) -> None:
        observation = self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == 15

        observation.delete()  # e.g. the admin recording-delete flow

        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == 15

    def test_no_double_count_across_pending_to_succeeded(self) -> None:
        observation = self._make_observation(status=ObservationStatus.PENDING)
        assert (
            compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == 15
        )  # reserved in-flight

        # The success transition flips status and writes the receipt, so the total stays 15.
        ReplayObservation.objects.filter(pk=observation.pk).update(
            status=ObservationStatus.SUCCEEDED, completed_at=timezone.now()
        )
        self._make_receipt(observation)
        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == 15


class TestComputeScannerBudget(_VisionQuotaTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Spend counting only runs for capped scanners; a wide-open limit keeps it from binding.
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=1_000_000)
        self.scanner.refresh_from_db()

    def _other_scanner(self) -> ReplayScanner:
        return ReplayScanner.objects.create(
            team=self.team,
            name="other-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
            credit_limit=1_000_000,
        )

    def test_no_limit_set_is_uncapped(self) -> None:
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=None)
        self.scanner.refresh_from_db()
        budget = compute_scanner_budget(self.scanner)
        assert budget.credit_limit is None
        assert budget.remaining is None
        assert not budget.exhausted
        assert not budget.blocked
        assert not budget.would_exceed(10**9)

    def test_an_uncapped_scanner_skips_the_spend_aggregates(self) -> None:
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=None)
        self.scanner.refresh_from_db()
        self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        # Uncapped budgets report zero usage by design: nothing gates on them and the spend UI
        # only renders for capped scanners, so the aggregates are skipped entirely.
        budget = compute_scanner_budget(self.scanner)
        assert budget.credits_used == 0
        assert not budget.blocked

    @parameterized.expand(
        [
            (ObservationStatus.SUCCEEDED, 15),
            (ObservationStatus.PENDING, 15),
            (ObservationStatus.RUNNING, 15),
            (ObservationStatus.FAILED, 0),
            (ObservationStatus.INELIGIBLE, 0),
        ]
    )
    def test_counts_settled_receipts_and_in_flight_reservations(self, status: ObservationStatus, expected: int) -> None:
        is_in_flight = status in (ObservationStatus.PENDING, ObservationStatus.RUNNING)
        self._make_observation(status=status, completed_at=None if is_in_flight else timezone.now())
        assert compute_scanner_budget(self.scanner).credits_used == expected

    def test_another_scanners_spend_does_not_count(self) -> None:
        other = self._other_scanner()
        observation = ReplayObservation.objects.create(
            scanner=other,
            team=self.team,
            session_id="other-sess",
            status=ObservationStatus.SUCCEEDED,
            scanner_snapshot=_snapshot_for(other),
            triggered_by=ObservationTrigger.ON_DEMAND,
            completed_at=timezone.now(),
        )
        self._make_receipt(observation)
        assert compute_scanner_budget(self.scanner).credits_used == 0
        assert compute_scanner_budget(other).credits_used == 15

    def test_receipts_without_a_scanner_count_toward_nobody(self) -> None:
        observation = self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        ReplayObservationUsage.objects.filter(observation_id=observation.id).update(scanner_id=None)
        ReplayObservation.objects.filter(pk=observation.pk).delete()
        assert compute_scanner_budget(self.scanner).credits_used == 0

    def test_spend_in_a_previous_period_does_not_count(self) -> None:
        last_month = start_of_month(datetime.now(UTC)) - timedelta(days=1)
        self._make_observation(status=ObservationStatus.SUCCEEDED, created_at=last_month, completed_at=last_month)
        assert compute_scanner_budget(self.scanner).credits_used == 0

    def test_a_caller_supplied_period_is_billed_against(self) -> None:
        self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        previous = start_of_month(datetime.now(UTC)) - timedelta(days=1)
        period = BillingPeriod(start=start_of_month(previous), end=start_of_month(datetime.now(UTC)))
        assert compute_scanner_budget(self.scanner, period).credits_used == 0
        assert compute_scanner_budget(self.scanner).credits_used == 15

    def test_a_caller_supplied_period_scopes_in_flight_reservations_too(self) -> None:
        self._make_observation(status=ObservationStatus.RUNNING)
        previous = start_of_month(datetime.now(UTC)) - timedelta(days=1)
        period = BillingPeriod(start=start_of_month(previous), end=start_of_month(datetime.now(UTC)))
        assert compute_scanner_budget(self.scanner, period).credits_used == 0
        assert compute_scanner_budget(self.scanner).credits_used == 15

    def test_prices_one_more_observation_from_the_scanners_model(self) -> None:
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(model=ScannerModel.GEMINI_3_5_FLASH_LITE)
        self.scanner.refresh_from_db()
        assert compute_scanner_budget(self.scanner).credits_per_observation == 2

    def test_settled_credits_exclude_live_reservations(self) -> None:
        self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        self._make_observation(status=ObservationStatus.RUNNING)
        budget = compute_scanner_budget(self.scanner)
        assert budget.credits_used == 30
        assert budget.credits_settled == 15

    def test_an_observation_settling_between_the_budget_reads_never_vanishes(self) -> None:
        # Reservations are read before receipts, so a settlement between the reads is seen by both
        # (over-counted once, failing toward capped) instead of by neither (an admission past the cap).
        observation = self._make_observation(status=ObservationStatus.RUNNING)
        real_in_flight = quota._scanner_in_flight_credits

        def in_flight_then_settle(*args, **kwargs):
            reserved = real_in_flight(*args, **kwargs)
            ReplayObservation.objects.filter(pk=observation.pk).update(
                status=ObservationStatus.SUCCEEDED, completed_at=timezone.now()
            )
            observation.refresh_from_db()
            self._make_receipt(observation)
            return reserved

        with patch.object(quota, "_scanner_in_flight_credits", side_effect=in_flight_then_settle):
            budget = compute_scanner_budget(self.scanner)

        assert budget.credits_used >= 15


class TestScannerBudgetBlocked(SimpleTestCase):
    @parameterized.expand(
        [
            ("uncapped", None, 10_000, False, False, None),
            ("fresh_budget", 100, 0, False, False, 100),
            ("room_for_one_more", 100, 85, False, False, 15),
            # The gap `exhausted` misses: under one observation of headroom left, so the next
            # observation cannot be admitted even though usage has not reached the limit.
            ("less_than_one_observation_left", 100, 90, False, True, 10),
            ("exactly_at_the_limit", 100, 100, True, True, 0),
            ("overshot", 100, 130, True, True, 0),
        ]
    )
    def test_blocked_is_the_one_answer_for_out_of_budget(
        self,
        _name: str,
        credit_limit: int | None,
        credits_used: int,
        expected_exhausted: bool,
        expected_blocked: bool,
        expected_remaining: int | None,
    ) -> None:
        budget = ScannerBudget(
            credit_limit=credit_limit,
            credits_used=credits_used,
            period_start=datetime(2026, 8, 1, tzinfo=UTC),
            period_end=datetime(2026, 9, 1, tzinfo=UTC),
            credits_per_observation=15,
            credits_settled=credits_used,
        )
        assert budget.exhausted == expected_exhausted
        assert budget.blocked == expected_blocked
        assert budget.remaining == expected_remaining

    @parameterized.expand(
        [
            # A free model spends nothing, so it scans through and past the limit without blocking.
            ("at_the_limit_still_admits", 100, True, False),
            ("over_the_limit_blocks", 101, True, True),
        ]
    )
    def test_zero_cost_observations_block_only_when_strictly_over(
        self, _name: str, credits_used: int, expected_exhausted: bool, expected_blocked: bool
    ) -> None:
        budget = ScannerBudget(
            credit_limit=100,
            credits_used=credits_used,
            period_start=datetime(2026, 8, 1, tzinfo=UTC),
            period_end=datetime(2026, 9, 1, tzinfo=UTC),
            credits_per_observation=0,
            credits_settled=credits_used,
        )
        assert budget.exhausted == expected_exhausted
        assert budget.blocked == expected_blocked

    @parameterized.expand(
        [
            ("reservations_alone_cap_it", 30, 100, True, False),
            ("settled_spend_alone_caps_it", 95, 95, True, True),
            ("neither_caps_it", 30, 50, False, False),
        ]
    )
    def test_blocked_by_settled_spend_ignores_live_reservations(
        self,
        _name: str,
        credits_settled: int,
        credits_used: int,
        expected_blocked: bool,
        expected_blocked_by_settled: bool,
    ) -> None:
        budget = ScannerBudget(
            credit_limit=100,
            credits_used=credits_used,
            period_start=datetime(2026, 8, 1, tzinfo=UTC),
            period_end=datetime(2026, 9, 1, tzinfo=UTC),
            credits_per_observation=15,
            credits_settled=credits_settled,
        )
        assert budget.blocked == expected_blocked
        assert budget.blocked_by_settled_spend == expected_blocked_by_settled


class TestComputeScannerBudgets(_VisionQuotaTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Spend counting only runs for capped scanners; a wide-open limit keeps it from binding.
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=1_000_000)
        self.scanner.refresh_from_db()

    def test_returns_an_entry_for_every_requested_scanner_including_unspent(self) -> None:
        unspent = ReplayScanner.objects.create(
            team=self.team,
            name="unspent-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        result = compute_scanner_budgets(self.organization.id, [self.scanner.id, unspent.id])
        assert result[self.scanner.id].credits_used == 15
        assert result[unspent.id].credits_used == 0

    def test_reads_each_scanners_own_limit(self) -> None:
        capped = ReplayScanner.objects.create(
            team=self.team,
            name="capped-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
            credit_limit=300,
        )
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(credit_limit=None)
        result = compute_scanner_budgets(self.organization.id, [self.scanner.id, capped.id])
        assert result[self.scanner.id].credit_limit is None
        assert result[capped.id].credit_limit == 300

    def test_another_orgs_scanner_id_contributes_nothing(self) -> None:
        other_org = Organization.objects.create(name="other-budgets-org")
        other_team = Team.objects.create(organization=other_org, name="other-budgets-team")
        other_scanner = ReplayScanner.objects.create(
            team=other_team,
            name="other-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        ReplayScanner.objects.filter(pk=other_scanner.pk).update(credit_limit=1000)
        # One of each spend source, so dropping the org filter from any single query fails this.
        settled = ReplayObservation.objects.create(
            scanner=other_scanner,
            team=other_team,
            session_id="other-settled",
            status=ObservationStatus.SUCCEEDED,
            scanner_snapshot=_snapshot_for(other_scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
            completed_at=timezone.now(),
        )
        self._make_receipt(settled)
        ReplayObservation.objects.create(
            scanner=other_scanner,
            team=other_team,
            session_id="other-sess",
            status=ObservationStatus.RUNNING,
            scanner_snapshot=_snapshot_for(other_scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
        )
        result = compute_scanner_budgets(self.organization.id, [other_scanner.id])
        assert result[other_scanner.id].credits_used == 0
        assert result[other_scanner.id].credit_limit is None

    @parameterized.expand(
        [
            ("no_own_cap_free_credits_bind", None, 1_000_000, TEST_FREE_CREDITS, True, False, True),
            ("larger_own_cap_free_credits_bind", 100_000, 1_000_000, TEST_FREE_CREDITS, True, False, True),
            # The other scanner's spend fills the free credits, so they are full even though the own cap binds.
            ("tighter_own_cap_binds", 5, 1_000_000, 5, True, False, True),
            ("no_org_limit_free_credits_still_bind", None, None, TEST_FREE_CREDITS, True, False, True),
            ("org_limit_below_free_credits_binds", None, 1_000, 1_000, True, False, True),
            # In-flight work fills the own cap, but only the free credits are full of posted spend.
            (
                "settled_free_credits_still_block_under_in_flight_own_cap",
                "one_observation",
                1_000_000,
                "one_observation",
                True,
                True,
                True,
            ),
        ]
    )
    def test_free_only_scanner_draws_on_the_orgs_free_credits(
        self,
        _name: str,
        own_cap: int | str | None,
        org_limit: int | None,
        expected_limit: int | str,
        expected_blocked: bool,
        in_flight: bool,
        expected_free_credits_full: bool,
    ) -> None:
        cost = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH)
        own_cap = cost if own_cap == "one_observation" else own_cap
        expected_limit = cost if expected_limit == "one_observation" else expected_limit
        # Another scanner's spend leaves less than one observation of free credits.
        seed_scanner_spend(self.scanner, TEST_FREE_CREDITS - 10)
        free = ReplayScanner.objects.create(
            team=self.team,
            name="free-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
            credit_limit=own_cap,
            free_only=True,
        )
        if in_flight:
            ReplayObservation.objects.create(
                scanner=free,
                team=self.team,
                session_id="free-in-flight",
                status=ObservationStatus.RUNNING,
                scanner_snapshot=_snapshot_for(free),
                triggered_by=ObservationTrigger.ON_DEMAND,
            )
        with unsynced_allowance(credit_limit=org_limit):
            budget = compute_scanner_budgets(self.organization.id, [free.id])[free.id]
        assert (
            budget.credit_limit,
            budget.blocked,
            budget.blocked_by_settled_spend,
            budget.free_credits_filled_by_settled_spend,
        ) == (expected_limit, expected_blocked, True, expected_free_credits_full)

    def test_free_only_scanner_keeps_the_tighter_headroom_when_its_own_cap_is_settled_full(self) -> None:
        cost = observation_credits_for_model(ScannerModel.GEMINI_3_8_FLASH)
        free = ReplayScanner.objects.create(
            team=self.team,
            name="free-scanner",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
            credit_limit=2 * cost - 1,
            free_only=True,
        )
        # The own cap has posted spend that leaves less than one observation, but some room.
        seed_scanner_spend(free, cost)
        # The free credits have room for one more posted observation, but in-flight work takes it.
        seed_scanner_spend(self.scanner, TEST_FREE_CREDITS - 2 * cost)
        ReplayObservation.objects.create(
            scanner=self.scanner,
            team=self.team,
            session_id="other-in-flight",
            status=ObservationStatus.RUNNING,
            scanner_snapshot=_snapshot_for(self.scanner),
            triggered_by=ObservationTrigger.ON_DEMAND,
        )
        reserved = observation_credits_for_model(self.scanner.model)
        with unsynced_allowance(credit_limit=1_000_000):
            budget = compute_scanner_budgets(self.organization.id, [free.id])[free.id]
        # The own cap is what posted spend fills, so the notification must not blame the free credits.
        assert (budget.remaining, budget.blocked_by_settled_spend, budget.free_credits_filled_by_settled_spend) == (
            max(0, cost - reserved),
            True,
            False,
        )


class TestBillingSyncedQuota(_VisionQuotaTestCase):
    @parameterized.expand(
        [
            ("billing_limit_wins", {"limit": 42, "free_tier_units": 1_000}, (42, 1_000, 42)),
            ("synced_without_limit_is_uncapped", {"limit": None, "free_tier_units": 1_000}, (None, 1_000, 1_000)),
            ("float_limit_truncated", {"limit": 42.9, "free_tier_units": 1_000}, (42, 1_000, 42)),
            # A negative limit would read as permanently over; it must clamp to a hard block.
            ("negative_limit_clamped_to_zero", {"limit": -5, "free_tier_units": 1_000}, (0, 1_000, 0)),
            ("zero_free_tier_units_is_real", {"limit": None, "free_tier_units": 0}, (None, 0, 0)),
            # A free tier with no upper bound leaves only the org limit to stop a free-only scanner.
            ("free_tier_without_bound", {"limit": 500, "free_tier_units": None}, (500, None, 500)),
            # Anything short of a valid limit and free allocation is unsynced, never uncapped.
            ("malformed_limit_is_unsynced", {"limit": "42", "free_tier_units": 1_000}, (30, 20, 20)),
            ("missing_free_tier_units_is_unsynced", {"limit": None}, (30, 20, 20)),
            ("malformed_free_tier_units_is_unsynced", {"limit": None, "free_tier_units": "1000"}, (30, 20, 20)),
            ("negative_free_tier_units_is_unsynced", {"limit": None, "free_tier_units": -1}, (30, 20, 20)),
        ]
    )
    def test_allowance_source(
        self, _name: str, summary: dict, expected: tuple[int | None, int | None, int | None]
    ) -> None:
        self.organization.usage = {"replay_vision_credits": {"usage": 0, **summary}}
        self.organization.save()
        free = ReplayScanner.objects.create(
            team=self.team, name="free-scanner", scanner_type=ScannerType.MONITOR, free_only=True
        )

        with unsynced_allowance(credit_limit=30, free_credits=20):
            snapshot = compute_quota_snapshot(organization_id=self.organization.id)
            free_only_limit = compute_scanner_budgets(self.organization.id, [free.id])[free.id].credit_limit

        assert (snapshot.state.credit_limit, snapshot.state.free_monthly_credits, free_only_limit) == expected

    @parameterized.expand(
        [
            # Billing writes `{}` for products it doesn't manage yet; that's unsynced, not uncapped.
            ("empty_summary", {"replay_vision_credits": {}}),
            ("key_missing", {"events": {"limit": 100, "usage": 0}}),
            ("usage_empty", None),
        ]
    )
    def test_unsynced_org_gets_no_credits_and_requests_one_billing_sync(self, _name: str, usage: dict | None) -> None:
        self.organization.usage = usage
        self.organization.save()
        free = ReplayScanner.objects.create(
            team=self.team, name="free-scanner", scanner_type=ScannerType.MONITOR, free_only=True
        )

        with (
            patch.object(quota, "UNSYNCED_ALLOWANCE", None),
            patch("products.replay_vision.backend.quota.is_cloud", return_value=True),
            patch("posthog.tasks.sync_billing.sync_from_billing") as sync,
        ):
            snapshot = compute_quota_snapshot(organization_id=self.organization.id)
            budget = compute_scanner_budgets(self.organization.id, [free.id])[free.id]

        assert (
            snapshot.state.credit_limit,
            snapshot.state.free_monthly_credits,
            snapshot.state.awaiting_billing_sync,
        ) == (0, 0, True)
        assert budget.blocked
        sync.delay.assert_called_once_with(str(self.organization.id))

    def test_failed_billing_sync_enqueue_lets_the_next_read_retry(self) -> None:
        self.organization.usage = None
        self.organization.save()

        with (
            patch.object(quota, "UNSYNCED_ALLOWANCE", None),
            patch("products.replay_vision.backend.quota.is_cloud", return_value=True),
            patch("posthog.tasks.sync_billing.sync_from_billing") as sync,
        ):
            sync.delay.side_effect = [ConnectionError("broker down"), None]
            compute_quota_snapshot(organization_id=self.organization.id)
            compute_quota_snapshot(organization_id=self.organization.id)

        assert sync.delay.call_count == 2

    @parameterized.expand(
        [
            # An unlimited plan (billing syncs no limit) gets the override as its cap.
            (
                "caps_an_uncapped_org",
                {"replay_vision_credits": {"limit": None, "usage": 0, "free_tier_units": TEST_FREE_CREDITS}},
                500,
                500,
            ),
            (
                "tighter_override_wins",
                {"replay_vision_credits": {"limit": 42, "usage": 0, "free_tier_units": TEST_FREE_CREDITS}},
                10,
                10,
            ),
            # The override can only reduce credits; a looser value never overrides billing.
            (
                "looser_override_ignored",
                {"replay_vision_credits": {"limit": 42, "usage": 0, "free_tier_units": TEST_FREE_CREDITS}},
                9000,
                42,
            ),
        ]
    )
    def test_org_credit_limit_override(self, _name: str, usage: dict, override: int, expected_quota: int) -> None:
        self.organization.usage = usage
        self.organization.save()
        with patch.dict(
            "products.replay_vision.backend.quota.ORG_CREDIT_LIMIT_OVERRIDES",
            {str(self.organization.id): override},
        ):
            snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.state.credit_limit == expected_quota

    def test_override_for_another_org_changes_nothing(self) -> None:
        self.organization.usage = {
            "replay_vision_credits": {"limit": None, "usage": 0, "free_tier_units": TEST_FREE_CREDITS}
        }
        self.organization.save()
        with patch.dict(
            "products.replay_vision.backend.quota.ORG_CREDIT_LIMIT_OVERRIDES",
            {str(uuid.uuid4()): 500},
        ):
            snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.state.credit_limit is None

    @parameterized.expand(
        [
            ("canonical_id", '{"01234567-89ab-cdef-0123-456789abcdef": 500000}', {_ORG_ID: 500000}),
            # Written another way, the same org must still be capped rather than silently uncapped.
            ("uppercase_id", '{"01234567-89AB-CDEF-0123-456789ABCDEF": 500000}', {_ORG_ID: 500000}),
            ("unhyphenated_id", '{"0123456789abcdef0123456789abcdef": 500000}', {_ORG_ID: 500000}),
            # A negative cap would read as already over, so a typo blocks the org rather than freeing it.
            ("negative_value_clamped", '{"01234567-89ab-cdef-0123-456789abcdef": -5}', {_ORG_ID: 0}),
            ("not_an_object", "[1, 2]", {}),
            ("non_int_value", '{"01234567-89ab-cdef-0123-456789abcdef": "lots"}', {}),
            ("non_uuid_key", '{"not-an-org": 500000}', {}),
            # int(True) is 1, which would cap the org at a single credit rather than not at all.
            ("boolean_value", '{"01234567-89ab-cdef-0123-456789abcdef": true}', {}),
            ("invalid_json", "{nope", {}),
        ]
    )
    def test_parse_org_credit_limit_overrides(self, _name: str, raw: str, expected: dict) -> None:
        assert _parse_org_credit_limit_overrides(raw) == expected

    def test_one_bad_entry_does_not_void_the_others(self) -> None:
        raw = '{"not-an-org": 1, "01234567-89ab-cdef-0123-456789abcdef": 500000}'
        assert _parse_org_credit_limit_overrides(raw) == {_ORG_ID: 500000}

    def test_uncapped_org_is_never_exhausted(self) -> None:
        self.organization.usage = {
            "replay_vision_credits": {"limit": None, "usage": 0, "free_tier_units": TEST_FREE_CREDITS}
        }
        self.organization.save()
        self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())

        snapshot = compute_quota_snapshot(organization_id=self.organization.id)

        assert snapshot.state.credit_limit is None
        assert snapshot.state.remaining is None
        assert not snapshot.state.exhausted

    def test_billing_period_bounds_used_when_current(self) -> None:
        now = datetime.now(UTC)
        start = now - timedelta(days=10)
        end = now + timedelta(days=20)
        self.organization.usage = {"period": [start.isoformat(), end.isoformat()]}
        self.organization.save()
        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.state.period_start == start
        assert snapshot.state.period_end == end
        # Usage is counted against the billing window, not the calendar month.
        self._make_observation(
            status=ObservationStatus.SUCCEEDED,
            completed_at=start - timedelta(days=1),
            created_at=start - timedelta(days=1),
        )
        assert compute_quota_snapshot(organization_id=self.organization.id).state.credits_used == 0

    def test_naive_billing_period_does_not_crash(self) -> None:
        now = datetime.now(UTC)
        start = now - timedelta(days=5)
        end = now + timedelta(days=25)
        # A period stored without a tz offset must not raise when compared against tz-aware now.
        self.organization.usage = {
            "period": [start.replace(tzinfo=None).isoformat(), end.replace(tzinfo=None).isoformat()]
        }
        self.organization.save()
        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.state.period_start == start
        assert snapshot.state.period_end == end


class TestCurrentPeriodBounds(SimpleTestCase):
    @parameterized.expand(
        [
            ("current_period_kept", "2026-08-15", "2026-09-15", "2026-09-01", "2026-08-15", "2026-09-15"),
            # A lagging sync keeps the mid-month anniversary instead of snapping to the calendar month.
            ("stale_anniversary_rolls_by_month", "2026-08-15", "2026-09-15", "2026-09-20", "2026-09-15", "2026-10-15"),
            ("rolls_across_several_periods", "2026-08-15", "2026-09-15", "2026-12-01", "2026-11-15", "2026-12-15"),
            (
                "month_end_anniversary_keeps_its_day",
                "2026-01-31",
                "2026-02-28",
                "2026-04-05",
                "2026-03-31",
                "2026-04-30",
            ),
            ("yearly_plan_rolls_by_year", "2025-03-01", "2026-03-01", "2026-06-10", "2026-03-01", "2027-03-01"),
            # A period that is not a whole number of months rolls by its own length.
            ("fixed_length_rolls_by_length", "2026-08-01", "2026-08-31", "2026-09-05", "2026-08-31", "2026-09-30"),
            ("reversed_period_falls_back", "2026-09-15", "2026-08-15", "2026-09-20", "2026-09-01", "2026-10-01"),
            ("future_period_falls_back", "2026-10-15", "2026-11-15", "2026-09-20", "2026-09-01", "2026-10-01"),
        ]
    )
    def test_window_containing_now(
        self, _name: str, start: str, end: str, now: str, expected_start: str, expected_end: str
    ) -> None:
        organization = Organization(usage={"period": [f"{start}T00:00:00+00:00", f"{end}T00:00:00+00:00"]})
        period = _current_period_bounds(organization, datetime.fromisoformat(f"{now}T12:00:00+00:00"))
        assert period.start == datetime.fromisoformat(f"{expected_start}T00:00:00+00:00")
        assert period.end == datetime.fromisoformat(f"{expected_end}T00:00:00+00:00")

    def test_inclusive_period_end_still_rolls_by_month(self) -> None:
        # Billing closes a period a second before the next starts; the shortfall must not demote it to a fixed length.
        organization = Organization(usage={"period": ["2026-02-01T00:00:00+00:00", "2026-02-28T23:59:59+00:00"]})
        period = _current_period_bounds(organization, datetime.fromisoformat("2026-03-29T12:00:00+00:00"))
        assert period.start == datetime.fromisoformat("2026-03-01T00:00:00+00:00")
        assert period.end == datetime.fromisoformat("2026-03-31T23:59:59+00:00")


class TestProjectedMonthlyObservations(_VisionQuotaTestCase):
    def _make_scanner(
        self,
        *,
        team: Team,
        name: str,
        enabled: bool = True,
        estimate: int | None = None,
        model: ScannerModel = ScannerModel.GEMINI_3_8_FLASH,
        credit_limit: int | None = None,
        free_only: bool = False,
    ) -> None:
        scanner = ReplayScanner.objects.create(
            team=team,
            name=name,
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=model,
            enabled=enabled,
            credit_limit=credit_limit,
            free_only=free_only,
        )
        if estimate is not None:
            ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
                estimated_monthly_observations=estimate, estimated_at=timezone.now()
            )

    def test_sums_credit_weighted_estimates_across_org_teams(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="second-team")
        self._make_scanner(team=self.team, name="a", estimate=100)  # 100 × 5 credits
        self._make_scanner(team=other_team, name="b", estimate=250, model=ScannerModel.GEMINI_3_5_FLASH_LITE)  # 250 × 2
        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.projection.total == 100 * 15 + 250 * 2

    def test_disabled_and_unestimated_scanners_contribute_zero(self) -> None:
        self._make_scanner(team=self.team, name="disabled", enabled=False, estimate=500)
        self._make_scanner(team=self.team, name="unestimated", estimate=None)
        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.projection.total == 0

    @time_machine.travel("2026-09-16T00:00:00Z", tick=False)
    def test_a_capped_scanner_projects_at_most_its_remaining_limit(self) -> None:
        self._make_scanner(team=self.team, name="capped", estimate=100, credit_limit=200)  # 1500 uncapped
        self._make_scanner(team=self.team, name="roomy", estimate=10, credit_limit=9000)  # 150, under its cap
        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        # 15 of 30 days left: the 200 headroom pro-rated back to a 30-day rate is 400.
        assert snapshot.projection.total == 400 + 150

    @time_machine.travel("2026-09-16T00:00:00Z", tick=False)
    def test_free_only_scanners_share_the_orgs_free_credits_left(self) -> None:
        seed_scanner_spend(self.scanner, TEST_FREE_CREDITS - 500)
        self._make_scanner(team=self.team, name="free-a", estimate=100, free_only=True)  # 1500 uncapped
        self._make_scanner(team=self.team, name="free-b", estimate=100, free_only=True)  # 1500 uncapped
        with unsynced_allowance(credit_limit=1_000_000):
            snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        # 15 of 30 days left: the 500 free credits left, pro-rated back to a 30-day rate, cover both scanners.
        assert snapshot.projection.total == 1000

    @parameterized.expand(
        [
            ("room_left_after_the_other", 20, 1000 - 300),
            ("other_uses_it_all", 100, 0),
        ]
    )
    @time_machine.travel("2026-09-16T00:00:00Z", tick=False)
    def test_free_headroom_is_what_other_free_only_scanners_leave(
        self, _name: str, other_estimate: int, expected_left: int
    ) -> None:
        seed_scanner_spend(self.scanner, TEST_FREE_CREDITS - 500)
        self._make_scanner(team=self.team, name="free-other", estimate=other_estimate, free_only=True)
        with unsynced_allowance(credit_limit=1_000_000):
            projection = spend_projection(self.organization.id, include_free_headroom=True)
        # The 500 free credits left over 15 days are a 1000-credit monthly rate, shared with the other scanner.
        assert projection.free_only_monthly_credits_left == expected_left

    def test_other_orgs_scanners_not_counted(self) -> None:
        other_org = Organization.objects.create(name="other-projection-org")
        other_team = Team.objects.create(organization=other_org, name="other-projection-team")
        self._make_scanner(team=other_team, name="other", estimate=999)
        snapshot = compute_quota_snapshot(organization_id=self.organization.id)
        assert snapshot.projection.total == 0

    def test_unreported_spend_adds_spend_after_the_report_cutoff(self) -> None:
        ReplayScanner.objects.filter(pk=self.scanner.pk).update(enabled=True)
        self._make_scanner(team=self.team, name="paid", estimate=100)  # 100 × 15 credits
        quiet_org = Organization.objects.create(name="quiet-org")
        quiet_team = Team.objects.create(organization=quiet_org, name="quiet-team")
        self._make_scanner(team=quiet_team, name="off", enabled=False, estimate=999)
        switched_off_org = Organization.objects.create(name="switched-off-org")
        switched_off_team = Team.objects.create(organization=switched_off_org, name="switched-off-team")
        switched_off = ReplayScanner.objects.create(
            team=switched_off_team, name="was-on", scanner_type=ScannerType.MONITOR, scanner_config={"prompt": "p"}
        )
        with time_machine.travel("2026-09-15T12:00:00Z", tick=False):
            self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        with time_machine.travel("2026-09-16T03:00:00Z", tick=False):
            self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
            self._make_observation(status=ObservationStatus.RUNNING)
            seed_scanner_spend(switched_off, 30)
            with patch.object(
                quota,
                "_sum_active_backfill_remaining_credits",
                side_effect=lambda org_id: quota.BackfillCommitments(
                    paid=400 if org_id == self.organization.id else 0, free_only=0
                ),
            ):
                spend = quota.unreported_spend_by_org(report_cutoff=datetime(2026, 9, 16, tzinfo=UTC))

        # The 15-credit receipt and reservation after midnight count; the receipt before it is in the report.
        assert spend == {
            self.organization.id: UnreportedSpend(
                scanner_credits=round(1500 * (14 + 21 / 24) / 30) + 15 + 15, backfill_credits=400
            ),
            switched_off_org.id: UnreportedSpend(scanner_credits=30, backfill_credits=0),
        }


class TestVisionQuotaEndpoint(_VisionQuotaTestCase):
    @property
    def quota_url(self) -> str:
        return f"/api/environments/{self.team.id}/vision/quota/"

    def test_returns_static_quota_and_zero_usage_when_empty(self) -> None:
        resp = self.client.get(self.quota_url)
        assert resp.status_code == 200, resp.json()
        body = resp.json()
        assert body["credit_limit"] == TEST_FREE_CREDITS
        assert body["credits_used"] == 0
        assert body["credits_settled"] == 0
        assert body["credits_reserved"] == 0
        assert body["remaining"] == TEST_FREE_CREDITS
        assert body["exhausted"] is False
        assert body["projected_monthly_credits"] == 0
        assert body["free_monthly_credits"] == TEST_FREE_CREDITS
        assert body["awaiting_billing_sync"] is False
        assert "period_start" in body
        assert "period_end" in body

    def test_returns_fleet_projection(self) -> None:
        ReplayScannerSweepState.objects.unscoped().filter(pk=self.scanner.pk).update(
            estimated_monthly_observations=120, estimated_at=timezone.now()
        )
        resp = self.client.get(self.quota_url)
        assert resp.json()["projected_monthly_credits"] == 120 * 15

    def test_splits_settled_receipts_from_live_reservations(self) -> None:
        for _ in range(3):
            self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        self._make_observation(status=ObservationStatus.RUNNING)

        body = self.client.get(self.quota_url).json()
        assert body["credits_settled"] == 45
        assert body["credits_reserved"] == 15
        assert body["credits_used"] == 60
        assert body["remaining"] == TEST_FREE_CREDITS - 60


class TestVisionSpendSeriesEndpoint(_VisionQuotaTestCase):
    @property
    def series_url(self) -> str:
        return f"/api/environments/{self.team.id}/vision/quota/spend_series/"

    def _receipt(self, created_at: str, credits: int, organization_id: uuid.UUID | None = None) -> None:
        receipt = ReplayObservationUsage.objects.create(
            observation_id=uuid.uuid4(),
            organization_id=organization_id or self.organization.id,
            team_id=self.team.id,
            observation_created_at=datetime.fromisoformat(created_at),
            model=ScannerModel.GEMINI_3_8_FLASH,
            credits=credits,
        )
        ReplayObservationUsage.objects.filter(pk=receipt.pk).update(created_at=datetime.fromisoformat(created_at))

    @time_machine.travel("2026-03-10T12:00:00Z", tick=False)
    def test_zero_filled_daily_credits_from_period_start_through_today(self) -> None:
        self.organization.usage = {"period": ["2026-03-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"]}
        self.organization.save()
        self._receipt("2026-03-03T01:00:00+00:00", 15)
        self._receipt("2026-03-03T23:30:00+00:00", 5)
        self._receipt("2026-03-10T09:00:00+00:00", 2)
        # Previous period and another org: never in this series.
        self._receipt("2026-02-20T09:00:00+00:00", 99)
        other_org = Organization.objects.create(name="other-series-org")
        self._receipt("2026-03-03T09:00:00+00:00", 99, organization_id=other_org.id)

        resp = self.client.get(self.series_url)
        assert resp.status_code == 200, resp.json()
        body = resp.json()
        assert body["period_start"] == "2026-03-01T00:00:00Z"
        assert body["period_end"] == "2026-04-01T00:00:00Z"
        assert [d["date"] for d in body["days"]] == [f"2026-03-{day:02d}" for day in range(1, 11)]
        assert [d["credits"] for d in body["days"]] == [0, 0, 20, 0, 0, 0, 0, 0, 0, 2]


@patch("products.replay_vision.backend.scan_trigger.async_to_sync")
@patch("products.replay_vision.backend.scan_trigger.sync_connect")
class TestObserveQuotaEnforcement(_VisionQuotaTestCase):
    @property
    def observe_url(self) -> str:
        return f"/api/environments/{self.team.id}/vision/scanners/{self.scanner.id}/observe/"

    def test_returns_402_when_quota_exhausted(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        with unsynced_allowance(credit_limit=5):
            self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())

            resp = self.client.post(self.observe_url, data={"session_id": "sess-blocked"}, format="json")

            assert resp.status_code == 402, resp.json()
            body = resp.json()
            assert body["code"] == "quota_limit_exceeded"
            assert "would exceed your monthly Replay vision limit of $0.05" in body["detail"]
            mock_sync_connect.assert_not_called()
            mock_async_to_sync.assert_not_called()

    def test_returns_402_when_observation_would_exceed_remaining(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Not exhausted (15 of 25 used), but the next 15-credit observation would land at 30 > 25. The precheck
        # must reject it rather than only blocking once fully exhausted.
        with unsynced_allowance(credit_limit=25):
            self._make_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
            assert not compute_quota_snapshot(organization_id=self.organization.id).state.exhausted

            resp = self.client.post(self.observe_url, data={"session_id": "sess-would-exceed"}, format="json")

            assert resp.status_code == 402, resp.json()
            mock_sync_connect.assert_not_called()

    def test_allows_observe_when_under_quota(self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        resp = self.client.post(self.observe_url, data={"session_id": "sess-ok"}, format="json")
        assert resp.status_code == 202, resp.json()
        # Only the workflow start hits Temporal now; the team capacity check counts DB rows.
        mock_sync_connect.assert_called_once()

    def test_returns_429_when_team_at_in_flight_cap(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        with patch("products.replay_vision.backend.core.constants.MAX_IN_FLIGHT_APPLIES_PER_TEAM", 1):
            self._make_observation(status=ObservationStatus.RUNNING)

            resp = self.client.post(self.observe_url, data={"session_id": "sess-capped"}, format="json")

            assert resp.status_code == 429, resp.json()
            assert "observations running" in resp.json()["detail"]
            # Blocked before any workflow start.
            mock_sync_connect.assert_not_called()


class TestBillingPeriodValidation(SimpleTestCase):
    START = datetime(2026, 7, 1, tzinfo=UTC)

    def test_accepts_ordered_bounds(self) -> None:
        period = BillingPeriod(start=self.START, end=self.START + timedelta(days=31))
        assert period.end - period.start == timedelta(days=31)

    @parameterized.expand([("empty", timedelta(0)), ("reversed", timedelta(seconds=-1))])
    def test_rejects_empty_or_reversed_window(self, _name: str, delta: timedelta) -> None:
        with self.assertRaisesRegex(ValueError, "start"):
            BillingPeriod(start=self.START, end=self.START + delta)
