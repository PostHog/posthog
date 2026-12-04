from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.signals.backend.models import SignalReport, SignalSpend, SignalTeamConfig
from products.signals.backend.pacing import daily_allowance_credits, daily_pacing_gate, defer_report_research
from products.signals.backend.research_recovery import start_deferred_research_reports

PERIOD = ["2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z"]
# Eleven days into the period, so 21 days are left with today counted.
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)


class TestDailyAllowance(SimpleTestCase):
    @parameterized.expand(
        [
            ("middle_of_period", 3100, 1000, datetime(2026, 12, 11, tzinfo=UTC), "2027-01-01T00:00:00Z", 100),
            ("last_day_gets_the_rest", 3100, 1000, datetime(2026, 12, 31, tzinfo=UTC), "2027-01-01T00:00:00Z", 2100),
            ("inclusive_period_end", 3100, 1000, datetime(2026, 12, 31, tzinfo=UTC), "2026-12-31T23:59:59Z", 2100),
            ("limit_already_spent", 3100, 3500, datetime(2026, 12, 11, tzinfo=UTC), "2027-01-01T00:00:00Z", 0),
        ]
    )
    def test_allowance_is_an_equal_share_of_what_is_left(
        self, _name: str, limit: int, spent: int, day_start: datetime, period_end: str, expected: int
    ) -> None:
        assert (
            daily_allowance_credits(
                limit=limit,
                spent_before_today=spent,
                day_start=day_start,
                period_end=datetime.fromisoformat(period_end),
            )
            == expected
        )


@time_machine.travel(NOW, tick=False)
class TestDailyPacingGate(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.usage = {
            "signals_spend_credits": {"billing_start_date": "2026-01-01", "limit": 3100, "usage": 1000},
            "period": PERIOD,
        }
        self.organization.save()
        self.config = SignalTeamConfig.objects.create(team=self.team, pace_daily_spend=True)
        self._spend("1000", finalized_at=datetime(2026, 12, 5, tzinfo=UTC))
        flag = patch("posthoganalytics.feature_enabled", return_value=True)
        flag.start()
        self.addCleanup(flag.stop)

    def _spend(self, amount: str, *, finalized_at: datetime | None) -> None:
        SignalSpend.objects.for_team(self.team.id).create(
            team=self.team,
            signal_id=uuid4(),
            kind=SignalSpend.Kind.AD_HOC,
            spend=Decimal(amount),
            finalized_at=finalized_at,
            usage_billing=True,
        )

    @parameterized.expand(
        [
            ("under_allowance", "99", True, True, False),
            ("at_allowance", "100", True, True, True),
            ("running_spend_counts_today", "100", False, True, True),
            ("pacing_off", "100", True, False, False),
        ]
    )
    def test_gate_compares_todays_spend_with_the_allowance(
        self, _name: str, today: str, finalized: bool, pace: bool, limited: bool
    ) -> None:
        self._spend(today, finalized_at=NOW if finalized else None)
        self.config.pace_daily_spend = pace
        self.config.save()

        gate = daily_pacing_gate(self.team)

        assert gate.limited is limited
        assert gate.allowance_credits == (100 if pace else None)

    def test_legacy_pull_request_credits_are_not_paced(self) -> None:
        self.organization.usage = {"signals_credits": {"limit": 10, "usage": 0}, "period": PERIOD}
        self.organization.save()
        self._spend("5000", finalized_at=NOW)

        assert daily_pacing_gate(self.team).limited is False

    def test_deferred_research_starts_when_the_next_day_has_room(self) -> None:
        self._spend("100", finalized_at=NOW)
        report = SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.CANDIDATE, triggering_signal_id=uuid4()
        )
        client = AsyncMock()

        assert defer_report_research(self.team.id, str(report.id)) is True
        with patch("products.signals.backend.research_recovery.async_connect", AsyncMock(return_value=client)):
            assert start_deferred_research_reports() == 0
            client.start_workflow.assert_not_called()

            with time_machine.travel(datetime(2026, 12, 12, 1, tzinfo=UTC), tick=False):
                assert start_deferred_research_reports() == 1

        report.refresh_from_db()
        assert report.research_deferred_at is None
        started = client.start_workflow.call_args.args[1]
        assert (started.report_id, started.signal_id) == (str(report.id), str(report.triggering_signal_id))

    def test_failed_start_keeps_the_report_deferred(self) -> None:
        report = SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.CANDIDATE,
            research_deferred_at=datetime(2026, 12, 10, tzinfo=UTC),
        )
        client = AsyncMock()
        client.start_workflow.side_effect = RuntimeError("temporal unavailable")

        with patch("products.signals.backend.research_recovery.async_connect", AsyncMock(return_value=client)):
            assert start_deferred_research_reports() == 0

        report.refresh_from_db()
        assert report.research_deferred_at == datetime(2026, 12, 10, tzinfo=UTC)
