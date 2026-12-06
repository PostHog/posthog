from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
import time_machine
from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import AsyncMock, patch

from django.apps import apps
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from django.utils import timezone

from asgiref.sync import sync_to_async
from parameterized import parameterized
from rest_framework import status
from temporalio.testing import ActivityEnvironment

from posthog.models import Team

from products.signals.backend.models import SignalScoutConfig, SignalScoutRun
from products.signals.backend.quota import SelfDrivingQuotaGate
from products.signals.backend.scout_harness.limits import SCOUT_TRIAL_METADATA_KEY
from products.signals.backend.scout_harness.run_gates import check_scout_spend_limit
from products.signals.backend.scout_harness.serializers import SignalScoutConfigUpdateSerializer
from products.signals.backend.scout_harness.spend_limits import spend_limit_states
from products.signals.backend.temporal.agentic.scout_scheduler import RunSignalsScoutInput, run_signals_scout_activity
from products.skills.backend.models.skills import LLMSkill

_FLAG = "products.signals.backend.scout_harness.run_gates._read_flag_payload"
_QUOTA = "products.signals.backend.scout_harness.run_gates.self_driving_quota_gate"
_START = "products.signals.backend.temporal.agentic.scout_scheduler.start_manual_signals_scout_run"
_CONNECT = "products.signals.backend.scout_harness.views.sync_connect"
_READ_ENABLED = "products.signals.backend.scout_harness.spend_limits.scout_spend_limit_enabled"
_WRITE_ENABLED = "products.signals.backend.scout_harness.serializers.scout_spend_limit_enabled"


def _record_run(config: SignalScoutConfig, *, cents: int | None, age: timedelta, trial: bool = False) -> None:
    Task = apps.get_model("tasks", "Task")
    TaskRun = apps.get_model("tasks", "TaskRun")
    task = Task.objects.create(
        team=config.team, title="scout run", description="scout run", origin_product=Task.OriginProduct.SIGNALS_SCOUT
    )
    run = SignalScoutRun.all_teams.create(
        task_run=TaskRun.objects.create(task=task, team=config.team),
        team=config.team,
        scout_config=config,
        skill_name=config.skill_name,
        skill_version=1,
        total_spend=cents,
        metadata={SCOUT_TRIAL_METADATA_KEY: {"version": 1}} if trial else {},
    )
    SignalScoutRun.all_teams.filter(pk=run.pk).update(created_at=timezone.now() - age)


class TestScoutSpendInWindow(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.flag = patch(_READ_ENABLED, return_value=True).start()
        self.addCleanup(patch.stopall)

    def _config(self, skill_name: str, window: str | None, limit: str | None = "5.00") -> SignalScoutConfig:
        return SignalScoutConfig.all_teams.create(
            team=self.team,
            skill_name=skill_name,
            spend_limit_usd=Decimal(limit) if limit is not None and window is not None else None,
            spend_limit_window=window,
        )

    @parameterized.expand(
        [
            ("under_limit", "week", [(300, timedelta(days=1))], Decimal("3"), False, None),
            (
                "at_limit",
                "week",
                [(300, timedelta(days=1)), (200, timedelta(days=6))],
                Decimal("5"),
                True,
                timedelta(days=1),
            ),
            (
                "over_limit_until_two_runs_leave",
                "week",
                [
                    (100, timedelta(days=6)),
                    (None, timedelta(days=5, hours=12)),
                    (200, timedelta(days=5)),
                    (400, timedelta(days=1)),
                ],
                Decimal("7"),
                True,
                timedelta(days=2),
            ),
            (
                "spend_left_the_window",
                "day",
                [(300, timedelta(hours=2)), (400, timedelta(days=2))],
                Decimal("3"),
                False,
                None,
            ),
            (
                "month_window",
                "month",
                [(400, timedelta(days=29)), (900, timedelta(days=31))],
                Decimal("4"),
                False,
                None,
            ),
            (
                "null_spend_counts_as_zero",
                "week",
                [(None, timedelta(hours=1)), (499, timedelta(hours=1))],
                Decimal("4.99"),
                False,
                None,
            ),
            (
                "trial_spend_counts",
                "week",
                [(300, timedelta(days=1))],
                Decimal("5"),
                True,
                timedelta(days=5),
                [(200, timedelta(days=2)), (900, timedelta(days=8))],
            ),
        ]
    )
    def test_window_spend_decides_the_gate(
        self,
        _name: str,
        window: str,
        runs: list[tuple[int | None, timedelta]],
        spend_usd: Decimal,
        reached: bool,
        resumes_in: timedelta | None,
        trial_runs: list[tuple[int | None, timedelta]] | None = None,
    ) -> None:
        with time_machine.travel(timezone.now(), tick=False):
            config = self._config("signals-scout-errors", window)
            for cents, age in runs:
                _record_run(config, cents=cents, age=age)
            for cents, age in trial_runs or []:
                _record_run(config, cents=cents, age=age, trial=True)

            state = spend_limit_states([config], include_resumes_at=True)[config.pk]
            rejection = check_scout_spend_limit(config)

            assert (state.spend_in_window_usd, state.reached) == (spend_usd, reached)
            assert state.resumes_at == (timezone.now() + resumes_in if resumes_in else None)
            assert (rejection.reason if rejection else None) == ("scout_spend_limit_reached" if reached else None)

    def test_configs_with_different_windows_share_one_query_and_unlimited_ones_run_none(self) -> None:
        daily = self._config("signals-scout-errors", "day")
        weekly = self._config("signals-scout-revenue", "week")
        unlimited = self._config("signals-scout-general", None)
        for config in (daily, weekly, unlimited):
            _record_run(config, cents=300, age=timedelta(days=2))
            _record_run(config, cents=200, age=timedelta(hours=1))

        # One read of the projects for the flag, and one of the spend.
        with self.assertNumQueries(2):
            states = spend_limit_states([daily, weekly, unlimited])
        with self.assertNumQueries(0):
            assert check_scout_spend_limit(unlimited) is None
        # The resume time costs a query only when some scout is at its limit.
        with self.assertNumQueries(2):
            spend_limit_states([daily, unlimited], include_resumes_at=True)
        with self.assertNumQueries(3):
            spend_limit_states([daily, weekly, unlimited], include_resumes_at=True)

        assert {pk: state.spend_in_window_usd for pk, state in states.items()} == {
            daily.pk: Decimal("2"),
            weekly.pk: Decimal("5"),
        }

    def test_a_stored_limit_is_ignored_while_the_flag_is_off(self) -> None:
        config = self._config("signals-scout-errors", "week")
        _record_run(config, cents=900, age=timedelta(days=1))
        self.flag.return_value = False

        assert spend_limit_states([config]) == {}
        assert check_scout_spend_limit(config) is None


class TestScoutSpendLimitValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("both", {"spend_limit_usd": "5", "spend_limit_window": "week"}, None),
            ("cleared_together", {"spend_limit_usd": None, "spend_limit_window": None}, None),
            ("limit_without_window", {"spend_limit_usd": "5"}, "spend_limit_window"),
            ("window_without_limit", {"spend_limit_window": "week"}, "spend_limit_usd"),
            ("zero_limit", {"spend_limit_usd": "0", "spend_limit_window": "week"}, "spend_limit_usd"),
            ("negative_limit", {"spend_limit_usd": "-1", "spend_limit_window": "week"}, "spend_limit_usd"),
            ("unknown_window", {"spend_limit_usd": "5", "spend_limit_window": "year"}, "spend_limit_window"),
        ]
    )
    def test_limit_and_window_are_set_together(self, _name: str, data: dict[str, Any], error_field: str | None) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data=data, partial=True, context={"team": Team()})

        with patch(_WRITE_ENABLED, return_value=True):
            assert serializer.is_valid() == (error_field is None)
        assert list(serializer.errors) == ([error_field] if error_field else [])

    @parameterized.expand(
        [
            ("set", None, {"spend_limit_usd": "5", "spend_limit_window": "week"}, False),
            ("clear", "5.00", {"spend_limit_usd": None, "spend_limit_window": None}, True),
            ("resend_stored", "5.00", {"spend_limit_usd": "5.00", "spend_limit_window": "week"}, True),
            ("raise", "5.00", {"spend_limit_usd": "9.00", "spend_limit_window": "week"}, False),
        ]
    )
    def test_only_clearing_or_resending_a_limit_passes_while_the_flag_is_off(
        self, _name: str, stored: str | None, data: dict[str, Any], valid: bool
    ) -> None:
        config = SignalScoutConfig(
            spend_limit_usd=Decimal(stored) if stored else None, spend_limit_window="week" if stored else None
        )
        serializer = SignalScoutConfigUpdateSerializer(config, data=data, partial=True, context={"team": Team()})

        with patch(_WRITE_ENABLED, return_value=False):
            assert serializer.is_valid() == valid, serializer.errors

    @parameterized.expand(
        [
            ("limit_without_window", Decimal("5"), None),
            ("window_without_limit", None, "week"),
            ("zero_limit", Decimal("0"), "week"),
        ]
    )
    def test_the_model_refuses_a_limit_the_run_paths_would_ignore(
        self, _name: str, limit: Decimal | None, window: str | None
    ) -> None:
        with pytest.raises(ValidationError):
            SignalScoutConfig(spend_limit_usd=limit, spend_limit_window=window).clean()


class TestScoutSpendLimitAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        LLMSkill.objects.create(team=self.team, name="signals-scout-foo", description="Foo scout.", body="...")
        self.config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        for target, value in (
            (_FLAG, {"guaranteed_team_ids": [self.team.id]}),
            (_QUOTA, SelfDrivingQuotaGate(limited=False, enforced=False)),
            (_START, "wf-123"),
            (_READ_ENABLED, True),
            (_WRITE_ENABLED, True),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        connect = patch(_CONNECT)
        connect.start()
        self.addCleanup(connect.stop)

    def _set_limit(self, limit: str) -> dict[str, Any]:
        response = self.client.patch(
            f"/api/projects/{self.team.id}/signals/scout/configs/{self.config.id}/",
            data={"spend_limit_usd": limit, "spend_limit_window": "week"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def test_listing_limited_scouts_reads_the_flag_once_while_it_is_off(self) -> None:
        for name in ("signals-scout-foo", "signals-scout-bar"):
            SignalScoutConfig.objects.update_or_create(
                team=self.team,
                skill_name=name,
                defaults={"spend_limit_usd": Decimal("5.00"), "spend_limit_window": "week"},
            )

        with patch(_READ_ENABLED, return_value=False) as flag:
            response = self.client.get(f"/api/projects/{self.team.id}/signals/scout/configs/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        limited = [row for row in response.json() if row["spend_limit_usd"] is not None]
        assert [(row["spend_in_window_usd"], row["spend_limit_reached"]) for row in limited] == [(None, False)] * 2
        assert flag.call_count == 1

    def test_run_now_is_refused_at_the_limit_until_the_limit_is_raised(self) -> None:
        _record_run(self.config, cents=500, age=timedelta(days=1))
        run_url = f"/api/projects/{self.team.id}/signals/scout/configs/{self.config.id}/run/"

        at_limit = self._set_limit("5.00")
        refused = self.client.post(run_url)
        raised = self._set_limit("10.00")
        dispatched = self.client.post(run_url)

        assert (at_limit["spend_in_window_usd"], at_limit["spend_limit_reached"]) == (5.0, True)
        assert at_limit["spend_limit_resumes_at"] is not None
        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS, refused.json()
        assert "spend limit" in refused.json()["detail"]
        assert (raised["spend_limit_usd"], raised["spend_limit_reached"], raised["spend_limit_resumes_at"]) == (
            10.0,
            False,
            None,
        )
        assert dispatched.status_code == status.HTTP_202_ACCEPTED, dispatched.json()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_a_planned_run_is_skipped_when_the_scout_reached_its_limit_before_it_started(ateam):
    def _over_limit_config() -> None:
        config = SignalScoutConfig.all_teams.create(
            team=ateam, skill_name="signals-scout-errors", spend_limit_usd=Decimal("5.00"), spend_limit_window="week"
        )
        _record_run(config, cents=500, age=timedelta(hours=1))

    await sync_to_async(_over_limit_config)()
    arun = AsyncMock()

    with (
        patch(_READ_ENABLED, return_value=True),
        patch("products.signals.backend.scout_harness.runner.arun_signals_scout", arun),
    ):
        output = await ActivityEnvironment().run(
            run_signals_scout_activity, RunSignalsScoutInput(team_id=ateam.id, skill_name="signals-scout-errors")
        )

    assert output.skip_reason == "scout_spend_limit_reached"
    arun.assert_not_called()
