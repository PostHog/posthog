from datetime import timedelta
from decimal import Decimal
from typing import Any

from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import patch

from django.apps import apps
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from products.signals.backend.models import SignalScoutConfig, SignalScoutRun
from products.signals.backend.quota import SelfDrivingQuotaGate
from products.signals.backend.scout_harness.limits import SCOUT_TRIAL_METADATA_KEY
from products.signals.backend.scout_harness.run_gates import check_scout_spend_limit
from products.signals.backend.scout_harness.serializers import SignalScoutConfigUpdateSerializer
from products.signals.backend.scout_harness.spend_limits import spend_limit_states
from products.skills.backend.models.skills import LLMSkill

_FLAG = "products.signals.backend.scout_harness.run_gates._read_flag_payload"
_QUOTA = "products.signals.backend.scout_harness.run_gates.self_driving_quota_gate"
_START = "products.signals.backend.temporal.agentic.scout_scheduler.start_manual_signals_scout_run"
_CONNECT = "products.signals.backend.scout_harness.views.sync_connect"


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
    def _config(self, skill_name: str, window: str | None, limit: str | None = "5.00") -> SignalScoutConfig:
        return SignalScoutConfig.all_teams.create(
            team=self.team,
            skill_name=skill_name,
            spend_limit_usd=Decimal(limit) if limit is not None and window is not None else None,
            spend_limit_window=window,
        )

    @parameterized.expand(
        [
            ("under_limit", "week", [(300, timedelta(days=1))], Decimal("3"), False),
            ("at_limit", "week", [(300, timedelta(days=1)), (200, timedelta(days=6))], Decimal("5"), True),
            (
                "spend_left_the_window",
                "day",
                [(300, timedelta(hours=2)), (400, timedelta(days=2))],
                Decimal("3"),
                False,
            ),
            ("month_window", "month", [(400, timedelta(days=29)), (900, timedelta(days=31))], Decimal("4"), False),
            (
                "null_spend_counts_as_zero",
                "week",
                [(None, timedelta(hours=1)), (499, timedelta(hours=1))],
                Decimal("4.99"),
                False,
            ),
        ]
    )
    def test_window_spend_decides_the_gate(
        self, _name: str, window: str, runs: list[tuple[int | None, timedelta]], spend_usd: Decimal, reached: bool
    ) -> None:
        config = self._config("signals-scout-errors", window)
        for cents, age in runs:
            _record_run(config, cents=cents, age=age)
        # A private trial run never counts, however much it spent.
        _record_run(config, cents=10_000, age=timedelta(hours=1), trial=True)

        state = spend_limit_states([config])[config.pk]
        rejection = check_scout_spend_limit(config)

        assert (state.spend_in_window_usd, state.reached) == (spend_usd, reached)
        assert (rejection.reason if rejection else None) == ("scout_spend_limit_reached" if reached else None)

    def test_configs_with_different_windows_share_one_query_and_unlimited_ones_run_none(self) -> None:
        daily = self._config("signals-scout-errors", "day")
        weekly = self._config("signals-scout-revenue", "week")
        unlimited = self._config("signals-scout-general", None)
        for config in (daily, weekly, unlimited):
            _record_run(config, cents=300, age=timedelta(days=2))
            _record_run(config, cents=200, age=timedelta(hours=1))

        with self.assertNumQueries(1):
            states = spend_limit_states([daily, weekly, unlimited])
        with self.assertNumQueries(0):
            assert check_scout_spend_limit(unlimited) is None

        assert {pk: state.spend_in_window_usd for pk, state in states.items()} == {
            daily.pk: Decimal("2"),
            weekly.pk: Decimal("5"),
        }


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
        serializer = SignalScoutConfigUpdateSerializer(data=data, partial=True)

        assert serializer.is_valid() == (error_field is None)
        assert list(serializer.errors) == ([error_field] if error_field else [])


class TestScoutSpendLimitAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        LLMSkill.objects.create(team=self.team, name="signals-scout-foo", description="Foo scout.", body="...")
        self.config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        for target, value in (
            (_FLAG, {"guaranteed_team_ids": [self.team.id]}),
            (_QUOTA, SelfDrivingQuotaGate(limited=False, enforced=False)),
            (_START, "wf-123"),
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

    def test_run_now_is_refused_at_the_limit_until_the_limit_is_raised(self) -> None:
        _record_run(self.config, cents=500, age=timedelta(days=1))
        run_url = f"/api/projects/{self.team.id}/signals/scout/configs/{self.config.id}/run/"

        at_limit = self._set_limit("5.00")
        refused = self.client.post(run_url)
        raised = self._set_limit("10.00")
        dispatched = self.client.post(run_url)

        assert (at_limit["spend_in_window_usd"], at_limit["spend_limit_reached"]) == (5.0, True)
        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS, refused.json()
        assert "spend limit" in refused.json()["detail"]
        assert (raised["spend_limit_usd"], raised["spend_limit_reached"]) == (10.0, False)
        assert dispatched.status_code == status.HTTP_202_ACCEPTED, dispatched.json()
