import uuid
import datetime as dt

from posthog.test.base import BaseTest

from parameterized import parameterized

from products.replay_vision.backend.admission_budget_parity import AdmissionBudgetDrift, admission_budget_drift
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.models.replay_vision_admission_budget import ReplayVisionAdmissionBudget
from products.replay_vision.backend.tests.helpers import make_scanner

_PERIOD = dt.datetime(2026, 11, 1, tzinfo=dt.UTC)


class TestAdmissionBudgetDrift(BaseTest):
    def _refreshed_scanner_with_row(self, name: str) -> ReplayScanner:
        scanner = make_scanner(self.team, name=name, credit_limit=500)
        refreshed_at = _PERIOD + dt.timedelta(days=5)
        ReplayScanner.all_origins.filter(pk=scanner.pk).update(
            admission_budget_period_start=_PERIOD,
            admission_budget_used=40,
            admission_credits_since_refresh=3,
            admission_budget_refreshed_at=refreshed_at,
        )
        ReplayVisionAdmissionBudget.objects.create(
            scanner_id=scanner.pk,
            organization_id=self.organization.id,
            credit_limit=500,
            period_start=_PERIOD,
            credits_used=40,
            credits_since_refresh=3,
            refreshed_at=refreshed_at,
        )
        return scanner

    def test_a_cold_cache_a_lagging_credit_limit_and_an_organization_row_are_in_parity(self) -> None:
        make_scanner(self.team, name="never refreshed")
        scanner = self._refreshed_scanner_with_row("refreshed")
        ReplayScanner.all_origins.filter(pk=scanner.pk).update(credit_limit=900)
        ReplayVisionAdmissionBudget.objects.create(
            scanner_id=None,
            organization_id=self.organization.id,
            credit_limit=None,
            period_start=_PERIOD,
            credits_used=0,
            credits_since_refresh=0,
            refreshed_at=_PERIOD,
        )

        assert admission_budget_drift() == AdmissionBudgetDrift(
            missing=0, differing=0, orphaned=0, missing_sample=(), differing_sample=(), orphaned_sample=()
        )

    @parameterized.expand(["missing", "differing", "orphaned"])
    def test_each_kind_of_drift_is_counted_and_sampled(self, kind: str) -> None:
        self._refreshed_scanner_with_row("in parity")
        drifted = self._refreshed_scanner_with_row("drifted")
        rows = ReplayVisionAdmissionBudget.objects.filter(organization_id=self.organization.id)
        if kind == "missing":
            rows.filter(scanner_id=drifted.pk).delete()
            expected_id = drifted.pk
        elif kind == "differing":
            rows.filter(scanner_id=drifted.pk).update(credits_since_refresh=4)
            expected_id = drifted.pk
        else:
            expected_id = uuid.uuid4()
            ReplayVisionAdmissionBudget.objects.create(
                scanner_id=expected_id,
                organization_id=self.organization.id,
                period_start=_PERIOD,
                credits_used=0,
                refreshed_at=_PERIOD,
            )

        drift = admission_budget_drift()

        assert {k: getattr(drift, k) for k in ("missing", "differing", "orphaned")} == {
            "missing": int(kind == "missing"),
            "differing": int(kind == "differing"),
            "orphaned": int(kind == "orphaned"),
        }
        assert getattr(drift, f"{kind}_sample") == (expected_id,)
        assert not drift.in_parity
