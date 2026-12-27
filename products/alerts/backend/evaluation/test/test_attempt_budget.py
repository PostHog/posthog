from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import time_machine
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.alerts.backend.evaluation.attempt_budget import attempt_outlasts

_NOW = datetime(2026, 9, 16, 12, 0, tzinfo=UTC)
_MODULE = "products.alerts.backend.evaluation.attempt_budget"


@time_machine.travel(_NOW, tick=False)
class TestAttemptOutlasts(SimpleTestCase):
    @parameterized.expand(
        [
            ("outside_an_activity", False, False, None, None, True),
            ("cancelled_attempt", True, True, timedelta(minutes=10), None, False),
            ("attempt_has_the_time", True, False, timedelta(minutes=10), None, True),
            ("attempt_ends_first", True, False, timedelta(minutes=2), None, False),
            ("retry_runs_out_of_its_schedule", True, False, timedelta(minutes=10), timedelta(minutes=12), False),
        ]
    )
    def test_whether_a_build_of_three_minutes_still_fits(
        self,
        _name: str,
        in_activity: bool,
        cancelled: bool,
        start_to_close: timedelta | None,
        schedule_to_close: timedelta | None,
        outlasts: bool,
    ) -> None:
        info = SimpleNamespace(
            current_attempt_scheduled_time=_NOW - timedelta(minutes=1),
            start_to_close_timeout=start_to_close,
            scheduled_time=_NOW - timedelta(minutes=10),
            schedule_to_close_timeout=schedule_to_close,
        )
        with (
            patch(f"{_MODULE}.activity.in_activity", return_value=in_activity),
            patch(f"{_MODULE}.activity.is_cancelled", return_value=cancelled),
            patch(f"{_MODULE}.activity.info", return_value=info),
        ):
            assert attempt_outlasts(180) is outlasts
