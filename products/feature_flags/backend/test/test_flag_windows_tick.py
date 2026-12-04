import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.models import Organization, Team
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.temporal.common.registration import validate_registration

from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.facade.temporal import TEMPORAL
from products.feature_flags.backend.flag_windows.baseline import BaselineHour, HourErrors
from products.feature_flags.backend.flag_windows.exposure import ExposureBucket
from products.feature_flags.backend.flag_windows.last_values import LastValueBucket
from products.feature_flags.backend.flag_windows.query import ConditionMatch
from products.feature_flags.backend.flag_windows.scoring import SCORE_BUDGET, SETTLE, score_team
from products.feature_flags.backend.flag_windows.tick import parse_watched_team_ids, tick_team, watched_team_ids
from products.feature_flags.backend.flag_windows.window import WEB_WINDOW_PARAMETERS
from products.feature_flags.backend.flag_windows.window_data import WindowData, start_of_hour
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.observation_window import FlagObservationWindow
from products.feature_flags.backend.temporal.flag_windows.types import TickFlagWindowsInputs, TickTeamFlagWindowsInputs
from products.feature_flags.backend.temporal.flag_windows.workflow import TickFlagWindowsWorkflow
from products.feature_flags.backend.test.flag_window_fixtures import exposure_counts, split

STARTED_AT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _filters(rollout: int, payloads: dict[str, Any] | None = None) -> dict[str, Any]:
    filters: dict[str, Any] = {"groups": [{"properties": [], "rollout_percentage": rollout}]}
    if payloads is not None:
        filters["payloads"] = payloads
    return filters


class _FlagEdits(BaseTest):
    def _flag(self, rollout: int, key: str = "new-checkout", **fields: Any) -> FeatureFlag:
        flag = FeatureFlag.objects.create(team=self.team, key=key, filters=_filters(rollout), **fields)
        # Creating the row logs an entry of its own, now.
        ActivityLog.objects.filter(team_id=self.team.pk, item_id=str(flag.pk)).delete()
        return flag

    def _edit(
        self, flag: FeatureFlag, before: int, after: int, at: datetime, payloads: dict[str, Any] | None = None
    ) -> None:
        FeatureFlag.objects.filter(pk=flag.pk).update(filters=_filters(after, payloads))
        entry = ActivityLog.objects.create(
            team_id=self.team.pk,
            scope="FeatureFlag",
            item_id=str(flag.pk),
            activity="updated",
            detail={
                "changes": [
                    {"field": "filters", "before": _filters(before, payloads), "after": _filters(after, payloads)}
                ]
            },
        )
        ActivityLog.objects.filter(pk=entry.pk).update(created_at=at)


class TestTickTeam(_FlagEdits):
    def _windows(self) -> list[str]:
        return [
            f"{window.config_before['filters']['groups'][0]['rollout_percentage']}% to "
            f"{window.config_after['filters']['groups'][0]['rollout_percentage']}%: {window.state} {window.close_reason}"
            for window in FlagObservationWindow.objects.for_team(self.team.pk).order_by("edited_at")
        ]

    @parameterized.expand([("a_tick_between_the_edits", True), ("both_edits_in_one_tick", False)])
    def test_the_ticks_store_the_windows_that_the_edits_open_and_close(self, _name: str, tick_between: bool) -> None:
        flag = self._flag(10)
        tick_team(self.team.pk, STARTED_AT)
        self._edit(flag, 10, 25, STARTED_AT + HOUR)
        if tick_between:
            tick_team(self.team.pk, STARTED_AT + 2 * HOUR)
        self._edit(flag, 25, 50, STARTED_AT + 4 * HOUR - timedelta(minutes=5))
        tick_team(self.team.pk, STARTED_AT + 4 * HOUR)
        tick_team(self.team.pk, STARTED_AT + 4 * HOUR + timedelta(minutes=5))

        assert self._windows() == ["10% to 25%: closed superseded", "25% to 50%: open None"]
        first, second = FlagObservationWindow.objects.for_team(self.team.pk).order_by("edited_at")
        assert second.previous_window_id == first.id

    def test_a_window_stores_the_configs_without_the_payloads(self) -> None:
        flag = self._flag(10)
        tick_team(self.team.pk, STARTED_AT)
        self._edit(flag, 10, 50, STARTED_AT + HOUR, payloads={"true": "encrypted-value"})
        tick_team(self.team.pk, STARTED_AT + 2 * HOUR)

        [window] = FlagObservationWindow.objects.for_team(self.team.pk)
        assert (window.config_before["filters"], window.config_after["filters"]) == (_filters(10), _filters(50))

    def test_the_first_tick_opens_no_window_for_the_edits_before_it(self) -> None:
        flag = self._flag(10)
        self._edit(flag, 10, 25, STARTED_AT - HOUR)

        tick_team(self.team.pk, STARTED_AT)
        tick_team(self.team.pk, STARTED_AT + timedelta(minutes=15))

        assert self._windows() == []

    def test_an_entry_written_after_a_tick_with_an_earlier_time_opens_a_window(self) -> None:
        flag = self._flag(10)
        tick_team(self.team.pk, STARTED_AT)
        tick_team(self.team.pk, STARTED_AT + HOUR)
        self._edit(flag, 10, 25, STARTED_AT + HOUR - timedelta(minutes=5))

        tick_team(self.team.pk, STARTED_AT + HOUR + timedelta(minutes=15))

        assert self._windows() == ["10% to 25%: open None"]

    @parameterized.expand(
        [
            ("saves_less_than_the_quiet_period_apart_open_one_window", 2, ["10% to 50%: open None"]),
            (
                "the_next_tick_reads_both_again_and_keeps_their_windows",
                7,
                ["10% to 25%: closed superseded", "25% to 50%: open None"],
            ),
        ]
    )
    def test_two_raises_inside_the_read_overlap(self, _name: str, minutes_apart: int, expected: list[str]) -> None:
        flag = self._flag(10)
        tick_team(self.team.pk, STARTED_AT)
        self._edit(flag, 10, 25, STARTED_AT + HOUR)
        self._edit(flag, 25, 50, STARTED_AT + HOUR + timedelta(minutes=minutes_apart))

        tick_team(self.team.pk, STARTED_AT + HOUR + timedelta(minutes=8))
        tick_team(self.team.pk, STARTED_AT + HOUR + timedelta(minutes=20))

        assert self._windows() == expected

    def test_a_cursor_older_than_the_longest_window_skips_the_edits_before_it(self) -> None:
        flag = self._flag(10)
        tick_team(self.team.pk, STARTED_AT)
        self._edit(flag, 10, 25, STARTED_AT + HOUR)

        tick_team(self.team.pk, STARTED_AT + WEB_WINDOW_PARAMETERS.max_duration + 2 * HOUR)

        assert self._windows() == []

    def test_a_flag_with_the_watch_turned_off_opens_no_window(self) -> None:
        flag = self._flag(10, rollback_suggestions_disabled=True)
        tick_team(self.team.pk, STARTED_AT)
        self._edit(flag, 10, 25, STARTED_AT + HOUR)

        tick_team(self.team.pk, STARTED_AT + 2 * HOUR)

        assert self._windows() == []

    def test_a_flag_that_an_experiment_takes_over_closes_its_window(self) -> None:
        flag = self._flag(10)
        tick_team(self.team.pk, STARTED_AT)
        self._edit(flag, 10, 25, STARTED_AT + HOUR)
        tick_team(self.team.pk, STARTED_AT + 2 * HOUR)
        create_experiment(team_id=self.team.pk, feature_flag_id=flag.id, name="New checkout")

        tick_team(self.team.pk, STARTED_AT + 3 * HOUR)

        assert self._windows() == ["10% to 25%: closed excluded"]

    @patch("products.feature_flags.backend.flag_windows.tick.get_instance_region", return_value="US")
    @patch("products.feature_flags.backend.flag_windows.tick.posthoganalytics.get_feature_flag_payload")
    def test_watches_only_the_teams_whose_organization_approved_ai_data_processing(
        self, get_payload: Any, _region: Any
    ) -> None:
        organization = Organization.objects.create(name="No AI", is_ai_data_processing_approved=False)
        unapproved = Team.objects.create(organization=organization)
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        get_payload.return_value = {"US": {"team_ids": [self.team.pk, unapproved.pk]}}

        assert watched_team_ids() == [self.team.pk]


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


class TestScoreTeam(_FlagEdits):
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
        FeatureFlag.objects.filter(pk=self.flag.pk).update(filters=_filters(10))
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
        assert 0 < scores[0] == scores[1]


class TestWatchedTeamIds(SimpleTestCase):
    @parameterized.expand(
        [
            ("the_entry_of_the_region", {"US": {"team_ids": [2, 3]}, "EU": {"team_ids": [4]}}, "US", {2, 3}),
            ("a_json_string", '{"US": {"team_ids": [2]}}', "US", {2}),
            ("no_entry_for_the_region", {"EU": {"team_ids": [4]}}, "US", set()),
            ("no_region", {"US": {"team_ids": [2]}}, None, set()),
            ("a_disabled_flag", None, "US", set()),
            ("ids_that_are_not_numbers", {"US": {"team_ids": ["2"]}}, "US", set()),
            ("a_boolean_id", {"US": {"team_ids": [True]}}, "US", set()),
        ]
    )
    def test_parse_watched_team_ids(self, _name: str, payload: object, region: str | None, expected: set[int]) -> None:
        assert parse_watched_team_ids(payload, region) == expected


def test_core_accepts_the_feature_flags_temporal_declaration() -> None:
    validate_registration("feature_flags", TEMPORAL)


async def test_a_team_whose_tick_fails_leaves_the_next_teams_to_tick() -> None:
    @activity.defn(name="list_flag_window_teams_activity")
    async def list_teams() -> list[int]:
        return [1, 2, 3]

    @activity.defn(name="tick_team_flag_windows_activity")
    async def tick(inputs: TickTeamFlagWindowsInputs) -> int:
        if inputs.team_id == 2:
            raise ApplicationError("The tick failed", non_retryable=True)
        return 1

    queue = "test-tick-flag-windows"
    async with (
        await WorkflowEnvironment.start_time_skipping() as environment,
        Worker(
            environment.client,
            task_queue=queue,
            workflows=[TickFlagWindowsWorkflow],
            activities=[list_teams, tick],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        changed = await environment.client.execute_workflow(
            TickFlagWindowsWorkflow.run, TickFlagWindowsInputs(), id=f"test-{uuid.uuid4()}", task_queue=queue
        )

    assert changed == 2
