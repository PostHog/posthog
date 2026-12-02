from datetime import UTC, datetime, timedelta
from typing import Optional

from django.test import SimpleTestCase

from parameterized import parameterized

from products.autoresearch.backend.training.schedule import ScheduleRun, research_schedule, scheduled_kickoff_reason

PIPELINE_CREATED_AT = datetime(2026, 8, 31, 12, tzinfo=UTC)


def _day(day: int) -> datetime:
    return datetime(2026, 9, 1, 2, tzinfo=UTC) + timedelta(days=day - 1)


def _run(kickoff_reason: str, status: str, day: int) -> ScheduleRun:
    return ScheduleRun(
        kickoff_reason=kickoff_reason,
        status=status,
        champion_promoted=False if status == "completed" else None,
        created_at=_day(day),
    )


class TestFailedRunBackoff(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "one_failed_run_keeps_the_interval",
                7,
                [("scheduled", "completed", 1), ("scheduled", "failed", 2)],
                9,
                None,
            ),
            (
                "two_failed_runs_double_the_interval",
                7,
                [("scheduled", "completed", 1), ("scheduled", "failed", 2), ("scheduled", "failed", 3)],
                17,
                2,
            ),
            (
                "three_failed_runs_quadruple_it",
                7,
                [("scheduled", "completed", 1), *[("scheduled", "failed", d) for d in (2, 3, 4)]],
                32,
                3,
            ),
            (
                "the_cap_holds",
                7,
                [("scheduled", "completed", 1), *[("scheduled", "failed", d) for d in (2, 3, 4, 5, 6, 7)]],
                35,
                6,
            ),
            (
                "an_interval_past_the_cap_is_not_shortened",
                30,
                [("scheduled", "completed", 1), ("scheduled", "failed", 2), ("scheduled", "failed", 3)],
                33,
                None,
            ),
            (
                "failed_manual_runs_count",
                7,
                [("scheduled", "completed", 1), ("manual", "failed", 2), ("manual", "failed", 3)],
                17,
                2,
            ),
            (
                "a_completed_manual_run_resets_it",
                7,
                [("scheduled", "failed", 1), ("scheduled", "failed", 2), ("manual", "completed", 3)],
                10,
                None,
            ),
            (
                "failed_rescue_runs_do_not_count",
                7,
                [("scheduled", "completed", 1), ("scheduled", "failed", 2), ("rescue", "failed", 3)],
                10,
                None,
            ),
            (
                "a_completed_rescue_run_resets_it",
                7,
                [
                    ("scheduled", "completed", 1),
                    *[("scheduled", "failed", d) for d in (2, 3)],
                    ("rescue", "completed", 4),
                ],
                11,
                None,
            ),
            ("explore_backs_off_from_one_day", 7, [("explore", "failed", 1), ("explore", "failed", 2)], 4, 2),
            ("a_null_interval_stays_manual_only", None, [("manual", "failed", d) for d in (1, 2, 3)], None, None),
        ]
    )
    def test_backoff(
        self,
        _name: str,
        research_interval_days: Optional[int],
        runs: list[tuple[str, str, int]],
        expected_next_day: Optional[int],
        expected_backoff: Optional[int],
    ) -> None:
        schedule = research_schedule(
            research_interval_days=research_interval_days,
            pipeline_created_at=PIPELINE_CREATED_AT,
            runs=[_run(*run) for run in runs],
        )

        expected_next = None if expected_next_day is None else _day(expected_next_day).replace(hour=0)
        assert (schedule.next_research_at, schedule.backoff_failed_runs) == (expected_next, expected_backoff)


class TestResearchModeSchedule(SimpleTestCase):
    @parameterized.expand(
        [
            ("refresh_keeps_the_research_interval", "refresh", 7, None, 8, "refresh"),
            ("a_longer_verdict_interval_spaces_refresh_runs", "refresh", 7, 14, 15, "refresh"),
            ("the_verdict_interval_is_capped", "refresh", 7, 60, 29, "refresh"),
            ("a_shorter_verdict_interval_never_shortens_it", "refresh", 30, 14, 31, "refresh"),
            ("waiting_schedules_no_research", "waiting_for_outcomes", 7, None, None, None),
            ("needs_attention_schedules_no_research", "needs_attention", 7, None, None, None),
            ("refresh_with_no_interval_stays_manual_only", "refresh", None, None, None, None),
        ]
    )
    def test_research_mode_schedule(
        self,
        _name: str,
        research_mode: str,
        research_interval_days: Optional[int],
        verdict_next_run_in_days: Optional[int],
        expected_next_day: Optional[int],
        expected_reason_when_due: Optional[str],
    ) -> None:
        # One explore run that promoted, so without the mode the burst would start another run the next day.
        runs = [
            ScheduleRun(
                kickoff_reason="explore",
                status="completed",
                champion_promoted=True,
                created_at=_day(1),
                verdict="refresh_only",
                verdict_next_run_in_days=verdict_next_run_in_days,
                verdict_applied=True,
            )
        ]
        schedule = research_schedule(
            research_interval_days=research_interval_days,
            pipeline_created_at=PIPELINE_CREATED_AT,
            runs=runs,
            research_mode=research_mode,
        )

        expected_next = None if expected_next_day is None else _day(expected_next_day).replace(hour=0)
        assert schedule.next_research_at == expected_next
        assert scheduled_kickoff_reason(schedule, _day(2)) is None
        assert scheduled_kickoff_reason(schedule, _day(60)) == expected_reason_when_due
