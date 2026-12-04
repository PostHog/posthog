from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from unittest.mock import patch

from parameterized import parameterized

from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.models import Team

from products.feature_flags.backend.flag_windows.baseline import BaselineHour, HourErrors
from products.feature_flags.backend.flag_windows.exposure import ExposureBucket
from products.feature_flags.backend.flag_windows.last_values import LastValueBucket
from products.feature_flags.backend.flag_windows.query import ConditionMatch
from products.feature_flags.backend.flag_windows.scoring import SCORE_BUDGET, SETTLE, score_team
from products.feature_flags.backend.flag_windows.tick import tick_team
from products.feature_flags.backend.flag_windows.window_data import WindowData, start_of_hour
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.observation_window import FlagObservationWindow
from products.feature_flags.backend.test.flag_window_fixtures import FlagEdits, exposure_counts, rollout_filters, split

STARTED_AT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
EDITED_AT = STARTED_AT + HOUR
SCORED_AT = EDITED_AT + 13 * HOUR + SETTLE + timedelta(minutes=5)


def _window_data(exposed_errors: int | None, hours: int = 13, caught_up_at: int | None = None) -> WindowData:
    """Buckets in which the exposed people have `exposed_errors` errors and the exposure share stays the same, or no
    bucket at all when None. From the bucket `caught_up_at` on, many more people have the flag and the unexposed people
    have as many errors."""
    if exposed_errors is None:
        return WindowData(exposure=(), errors=(), last_values=())
    since_edit = split(1000, 1000, (exposed_errors, 10))
    caught_up = split(100_000, 100_000, (exposed_errors, exposed_errors))
    counts = [caught_up if caught_up_at is not None and hour >= caught_up_at else since_edit for hour in range(hours)]
    exposure = tuple(
        ExposureBucket(
            start=EDITED_AT + hour * HOUR,
            in_bucket=exposure_counts(split(250, 750)),
            since_edit=exposure_counts(counts[hour], in_condition={ConditionMatch.REASON: counts[hour]}),
        )
        for hour in range(hours)
    )
    last_values = tuple(
        LastValueBucket(start=EDITED_AT + hour * HOUR, in_bucket=split(250, 750), since_edit=counts[hour])
        for hour in range(hours)
    )
    return WindowData(exposure=exposure, errors=(), last_values=last_values)


def _read_counts(data: WindowData) -> Any:
    return patch(
        "products.feature_flags.backend.flag_windows.scoring.read_window_data",
        side_effect=lambda _team, edits, _start, _end: {edit.id: data for edit in edits},
    )


def _no_errors(_team: Team, kinds: list[int | None], _day: date) -> dict[int | None, list[HourErrors]]:
    return {kind: [HourErrors(active=0, with_errors=0)] * 24 for kind in kinds}


def _no_baseline(_team: Team, kinds: list[int | None], day: date) -> dict[int | None, list[BaselineHour]]:
    midnight = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    return {kind: [BaselineHour(start=midnight + hour * HOUR, weeks=()) for hour in range(24)] for kind in kinds}


def _errors_on_the_edit_day(_team: Team, kinds: list[int | None], day: date) -> dict[int | None, list[HourErrors]]:
    errors = 100 if day == EDITED_AT.date() else 0
    return {kind: [HourErrors(active=1000, with_errors=errors)] * 24 for kind in kinds}


def _baseline_of_the_edit_day(_team: Team, kinds: list[int | None], day: date) -> dict[int | None, list[BaselineHour]]:
    midnight = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    weeks = (HourErrors(active=1000, with_errors=10), HourErrors(active=1000, with_errors=14))
    return {kind: [BaselineHour(start=midnight + hour * HOUR, weeks=weeks) for hour in range(24)] for kind in kinds}


class TestScoreTeam(FlagEdits):
    def setUp(self) -> None:
        super().setUp()
        baseline = patch("products.feature_flags.backend.flag_windows.scoring.error_baseline", side_effect=_no_baseline)
        hours = patch("products.feature_flags.backend.flag_windows.scoring.errors_by_hour", side_effect=_no_errors)
        self.error_baseline = baseline.start()
        self.errors_by_hour = hours.start()
        self.addCleanup(baseline.stop)
        self.addCleanup(hours.stop)
        self.flag = self._flag(10)
        tick_team(self.team.pk, STARTED_AT)
        self._edit(self.flag, 10, 25, EDITED_AT)
        tick_team(self.team.pk, EDITED_AT + HOUR)

    def _window(self) -> FlagObservationWindow:
        return FlagObservationWindow.objects.for_team(self.team.pk).get()

    @parameterized.expand(
        [
            ("errors_in_the_exposed_people", _window_data(200), 13, "suspicious", None),
            (
                "errors_in_the_exposed_people_in_an_earlier_hour",
                _window_data(200, caught_up_at=3),
                13,
                "suspicious",
                None,
            ),
            ("no_errors", _window_data(0), 13, "open", None),
            ("nobody_exposed", _window_data(None), 13, "closed", "no_reach"),
            ("a_stable_share_past_the_post_stable_delay", _window_data(0, hours=27), 27, "closed", "no_regression"),
        ]
    )
    def test_stores_what_the_state_machine_decides(
        self, _name: str, data: WindowData, hours: int, state: str, close_reason: str | None
    ) -> None:
        now = EDITED_AT + hours * HOUR + SETTLE + timedelta(minutes=5)
        with _read_counts(data):
            score_team(self.team.pk, now)

        window = self._window()
        assert (window.state, window.close_reason, window.scored_until) == (
            state,
            close_reason,
            EDITED_AT + hours * HOUR,
        )
        assert (window.suspicious_at, window.closed_at, window.score is None) == (
            now if state == "suspicious" else None,
            now if state == "closed" else None,
            close_reason == "no_reach",
        )

    def test_reads_the_counts_once_per_hour_once_it_settles(self) -> None:
        scored_until = []
        with _read_counts(_window_data(0)) as read:
            for now in (SCORED_AT, EDITED_AT + 14 * HOUR + timedelta(minutes=5), SCORED_AT + HOUR):
                score_team(self.team.pk, now)
                scored_until.append(self._window().scored_until)

        assert (read.call_count, scored_until) == (2, [EDITED_AT + 13 * HOUR] * 2 + [EDITED_AT + 14 * HOUR])

    @parameterized.expand(
        [
            ("counts", "read_window_data", ClickHouseQueryTimeOut("timeout")),
            ("error_hours", "errors_by_hour", ClickHouseQueryTimeOut("timeout")),
            (
                "last_values",
                "read_window_data",
                lambda _team, edits, _start, _end: {
                    edit.id: replace(_window_data(0), last_values=None) for edit in edits
                },
            ),
        ]
    )
    def test_a_query_that_runs_out_of_time_leaves_the_window_for_the_next_tick(
        self, _name: str, query: str, side_effect: Any
    ) -> None:
        with (
            _read_counts(_window_data(0)),
            patch(f"products.feature_flags.backend.flag_windows.scoring.{query}", side_effect=side_effect),
        ):
            score = score_team(self.team.pk, SCORED_AT)
        window = self._window()
        with _read_counts(_window_data(0)):
            score_team(self.team.pk, SCORED_AT + timedelta(minutes=15))

        assert (score.failed, window.state, window.scored_until) == (1, "open", None)
        assert self._window().scored_until == EDITED_AT + 13 * HOUR

    @parameterized.expand([("in_its_chunk", timedelta(minutes=90)), ("on_a_later_day", timedelta(days=1))])
    def test_a_window_whose_queries_run_out_of_time_leaves_the_other_windows(
        self, _name: str, later: timedelta
    ) -> None:
        other = self._flag(10, key="new-search")
        self._edit(other, 10, 25, EDITED_AT + later)
        tick_team(self.team.pk, EDITED_AT + later + HOUR)
        slow = str(
            FlagObservationWindow.objects.for_team(self.team.pk).get(feature_flag_id=self.flag.pk).activity_log_id
        )

        def read(_team: Team, edits: list[Any], _start: datetime, _end: datetime) -> dict[str, WindowData]:
            if any(edit.id == slow for edit in edits):
                raise ClickHouseQueryTimeOut("timeout")
            return {edit.id: _window_data(0) for edit in edits}

        now = SCORED_AT + later
        with patch("products.feature_flags.backend.flag_windows.scoring.read_window_data", side_effect=read):
            score = score_team(self.team.pk, now)

        scored = {
            window.feature_flag_id: window.scored_until
            for window in FlagObservationWindow.objects.for_team(self.team.pk)
        }
        assert (score.failed, scored) == (1, {self.flag.pk: None, other.pk: start_of_hour(now - SETTLE)})

    def test_starts_no_query_after_its_budget(self) -> None:
        clock = [0.0]

        def slow_errors(team: Team, kinds: list[int | None], day: date) -> dict[int | None, list[HourErrors]]:
            clock[0] += SCORE_BUDGET.total_seconds()
            return _no_errors(team, kinds, day)

        self.errors_by_hour.side_effect = slow_errors
        with (
            patch("products.feature_flags.backend.flag_windows.scoring.monotonic", side_effect=lambda: clock[0]),
            patch("products.feature_flags.backend.flag_windows.scoring.read_window_data") as read,
        ):
            score = score_team(self.team.pk, SCORED_AT)

        window = self._window()
        assert (self.errors_by_hour.call_count, read.call_count, score.failed, window.scored_until) == (1, 0, 1, None)

    @parameterized.expand(
        [
            ("a_life_cycle_close", {"state": "closed", "close_reason": "reverted", "closed_at": SCORED_AT}),
            ("a_later_score", {"scored_until": SCORED_AT}),
        ]
    )
    def test_keeps_what_another_tick_stores_while_the_score_runs(self, _name: str, stored: dict[str, Any]) -> None:
        def store_then_read(_team: Team, edits: list[Any], _start: datetime, _end: datetime) -> dict[str, WindowData]:
            FlagObservationWindow.objects.for_team(self.team.pk).update(**stored)
            return {edit.id: _window_data(200) for edit in edits}

        with patch("products.feature_flags.backend.flag_windows.scoring.read_window_data", side_effect=store_then_read):
            score_team(self.team.pk, SCORED_AT)

        window = self._window()
        assert {field: getattr(window, field) for field in stored} == stored

    def test_leaves_a_revert_to_the_life_cycle(self) -> None:
        FeatureFlag.objects.filter(pk=self.flag.pk).update(filters=rollout_filters(10))
        with _read_counts(_window_data(200)):
            score_team(self.team.pk, SCORED_AT)

        window = self._window()
        assert (window.state, window.scored_until) == ("open", None)

    def test_reads_the_errors_of_a_complete_day_once(self) -> None:
        self.errors_by_hour.side_effect = _errors_on_the_edit_day
        self.error_baseline.side_effect = _baseline_of_the_edit_day
        scores = []
        with _read_counts(_window_data(0)):
            for now in (SCORED_AT, SCORED_AT + HOUR):
                score_team(self.team.pk, now)
                scores.append(self._window().score)

        assert [call.args[2] for call in self.errors_by_hour.call_args_list] == [
            date(2026, 10, 1),
            date(2026, 10, 2),
            date(2026, 10, 2),
        ]
        assert scores[0] and scores[1] == scores[0]
