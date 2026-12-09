import io
import json
import secrets
import tempfile
import itertools
import dataclasses
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase

from parameterized import param, parameterized

from posthog.constants import GROUP_TYPES_LIMIT
from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.models import Team
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.test.persons import create_person

from products.early_access_features.backend.models import EarlyAccessFeature
from products.feature_flags.backend.exposure_change import FlagExposureConfig, classify_exposure_change
from products.feature_flags.backend.flag_windows.backtest import (
    DEFAULT_PARAMETERS,
    BacktestData,
    BacktestWindow,
    Label,
    dump_data,
    fetch_data,
    find_candidates,
    label_window,
    load_data,
    replay_window,
    run_backtest,
    summarize,
)
from products.feature_flags.backend.flag_windows.baseline import HOUR, BaselineHour, HourErrors
from products.feature_flags.backend.flag_windows.errors import ErrorBucket, ErrorCounts
from products.feature_flags.backend.flag_windows.exposure import ExposureBucket, exposure_by_bucket
from products.feature_flags.backend.flag_windows.history import FlagHistory, FlagVersion, flag_histories, settle
from products.feature_flags.backend.flag_windows.opening import watched_edit
from products.feature_flags.backend.flag_windows.query import WatchedCondition, WatchedEdit
from products.feature_flags.backend.flag_windows.window import CloseReason
from products.feature_flags.backend.flag_windows.window_data import ActorHours, WindowData
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.rollback_reason import RollbackReason
from products.feature_flags.backend.test.flag_window_fixtures import exposure_counts, split

EDITED_AT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
ROLLBACK_AT = EDITED_AT + timedelta(hours=6, minutes=30)
PEOPLE = 1000


def _flag(
    *rollouts: float,
    active: bool = True,
    payloads: Mapping[str, Any] | None = None,
    variants: Sequence[Mapping[str, Any]] | None = None,
    aggregation: int | None = None,
) -> FlagExposureConfig:
    filters: dict[str, Any] = {
        "aggregation_group_type_index": aggregation,
        "groups": [
            {"properties": [{"key": f"plan_{index}", "value": "pro", "type": "person"}], "rollout_percentage": rollout}
            for index, rollout in enumerate(rollouts)
        ],
    }
    if payloads is not None:
        filters["payloads"] = payloads
    if variants is not None:
        filters["multivariate"] = {"variants": list(variants)}
    return FlagExposureConfig(
        active=active,
        filters=filters,
        key="new-checkout",
        bucketing_identifier=None,
        ensure_experience_continuity=False,
    )


def _history(*versions: tuple[timedelta | None, FlagExposureConfig, RollbackReason | None]) -> FlagHistory:
    return FlagHistory(
        flag_id=1,
        versions=tuple(
            FlagVersion(
                since=EDITED_AT + offset if offset is not None else None,
                config=config,
                activity_log_id=f"entry-{index}" if offset is not None else None,
                rollback_reason=reason,
            )
            for index, (offset, config, reason) in enumerate(versions)
        ),
    )


ROLLED_BACK = _history(
    (None, _flag(10), None),
    (timedelta(0), _flag(25), None),
    (ROLLBACK_AT - EDITED_AT, _flag(25, active=False), None),
)


def _window() -> BacktestWindow:
    candidates = find_candidates([ROLLED_BACK], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)
    return candidates.windows[0]


def _data(
    errors_from_hour: int, new_errors: tuple[int, int] = (30, 0), until: timedelta = timedelta(days=2)
) -> BacktestData:
    """Exposure buckets whose errors make level 1 suspicious from `errors_from_hour` on, and new errors per hour before
    and after the rollback."""
    exposure = [
        ExposureBucket(
            start=EDITED_AT + hour * HOUR,
            in_bucket=exposure_counts(split(250, 750)),
            since_edit=exposure_counts(split(PEOPLE, PEOPLE, (200, 10) if hour >= errors_from_hour else (0, 0))),
        )
        for hour in range(12)
    ]
    rollback_hour = int((ROLLBACK_AT - EDITED_AT) / HOUR)
    errors = [
        ErrorBucket(
            start=EDITED_AT + hour * HOUR,
            in_bucket=ErrorCounts(with_errors=0, with_new_errors=new_errors[hour > rollback_hour], by_variant={}),
            since_edit=ErrorCounts(with_errors=0, with_new_errors=0, by_variant={}),
        )
        for hour in range(12)
        if hour != rollback_hour
    ]
    return BacktestData(
        team_id=1,
        windows={"entry-1": WindowData(exposure=tuple(exposure), errors=tuple(errors), last_values=None)},
        actors=(),
        until=EDITED_AT + until,
    )


class TestFindCandidates(SimpleTestCase):
    @parameterized.expand(
        [
            param("disabled_within_the_limit", disabled_after=timedelta(hours=6), rollback=True),
            param("disabled_after_the_limit", disabled_after=timedelta(hours=73), rollback=False),
        ]
    )
    def test_a_raise_opens_a_window_with_its_rollback(self, _: str, disabled_after: timedelta, rollback: bool) -> None:
        history = _history(
            (None, _flag(10), None),
            (timedelta(0), _flag(25), None),
            (disabled_after, _flag(25, active=False), None),
        )

        candidates = find_candidates([history], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)

        assert [window.edit.id for window in candidates.windows] == ["entry-1"]
        assert (candidates.windows[0].rollback is not None) == rollback
        assert candidates.misses == ()

    def test_a_raise_on_a_group_type_without_a_column_opens_no_window(self) -> None:
        history = _history(
            (None, _flag(10, aggregation=GROUP_TYPES_LIMIT), None),
            (timedelta(0), _flag(25, aggregation=GROUP_TYPES_LIMIT), None),
        )

        candidates = find_candidates([history], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)

        assert candidates.windows == ()

    @parameterized.expand(
        [
            param("disabled_within_the_limit_of_the_raise", disabled_after=timedelta(hours=5), rollback="entry-3"),
            param("disabled_after_the_limit_of_the_raise", disabled_after=timedelta(hours=73), rollback=None),
        ]
    )
    def test_a_partial_revert_opens_a_window_on_what_is_left_and_shares_the_rollback(
        self, _: str, disabled_after: timedelta, rollback: str | None
    ) -> None:
        history = _history(
            (None, _flag(0), None),
            (timedelta(0), _flag(50), None),
            (timedelta(hours=2), _flag(20), None),
            (disabled_after, _flag(20, active=False), None),
        )

        candidates = find_candidates([history], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)

        assert [
            (window.edit.id, window.window.config_before, window.rollback and window.rollback.activity_log_id)
            for window in candidates.windows
        ] == [("entry-1", _flag(0), rollback), ("entry-2", _flag(0), rollback)]
        assert candidates.misses == ()

    @parameterized.expand(
        [
            param("in_a_burst", apart=timedelta(minutes=1), windows=[("entry-3", _flag(10), _flag(40))]),
            param(
                "quiet_apart",
                apart=timedelta(minutes=5),
                windows=[
                    ("entry-1", _flag(10), _flag(20)),
                    ("entry-2", _flag(20), _flag(30)),
                    ("entry-3", _flag(30), _flag(40)),
                ],
            ),
        ]
    )
    def test_saves_in_a_burst_open_one_window_from_before_the_burst(
        self, _: str, apart: timedelta, windows: list[tuple[str, FlagExposureConfig, FlagExposureConfig]]
    ) -> None:
        history = _history(
            (None, _flag(10), None),
            *((apart * index, _flag(rollout), None) for index, rollout in enumerate((20, 30, 40))),
        )

        candidates = find_candidates([settle(history)], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)

        assert [
            (window.edit.id, window.window.config_before, window.window.config_after) for window in candidates.windows
        ] == windows

    @parameterized.expand(
        [
            param("from_the_start", steps=[_flag(100), _flag(50), _flag(0)], misses=[]),
            param(
                "after_an_edit_that_kept_exposure",
                steps=[_flag(100), _flag(100, payloads={"true": "{}"}), _flag(50), _flag(0)],
                misses=["entry-2"],
            ),
        ]
    )
    def test_a_ramp_down_in_steps_misses_at_most_its_first_step(
        self, _: str, steps: list[FlagExposureConfig], misses: list[str]
    ) -> None:
        history = _history(
            (None, steps[0], None), *((timedelta(hours=index), step, None) for index, step in enumerate(steps[1:]))
        )

        candidates = find_candidates([history], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)

        assert [miss.activity_log_id for miss in candidates.misses] == misses

    @parameterized.expand(
        [
            param("within_the_limit", lowered_after=timedelta(hours=2), reason=None, missed=True),
            param("after_the_limit", lowered_after=timedelta(hours=73), reason=None, missed=False),
            param(
                "after_the_limit_answered_errors",
                lowered_after=timedelta(hours=73),
                reason=RollbackReason.ERRORS,
                missed=True,
            ),
        ]
    )
    def test_a_rollback_after_an_edit_that_kept_exposure_is_a_trigger_miss(
        self, _: str, lowered_after: timedelta, reason: RollbackReason | None, missed: bool
    ) -> None:
        history = _history(
            (None, _flag(25), None),
            (timedelta(0), _flag(25, payloads={"true": "{}"}), None),
            (lowered_after, _flag(25, active=False), reason),
        )

        candidates = find_candidates([history], EDITED_AT, EDITED_AT + timedelta(days=4), DEFAULT_PARAMETERS)

        assert candidates.windows == ()
        assert [(miss.activity_log_id, miss.reason) for miss in candidates.misses] == (
            [("entry-2", reason)] if missed else []
        )


class TestReplay(SimpleTestCase):
    def test_a_tick_reads_only_the_buckets_that_ended_before_it(self) -> None:
        window = _window()

        replay = replay_window(
            window, ROLLED_BACK, _data(errors_from_hour=3), DEFAULT_PARAMETERS.window, condition_match=None
        )

        assert replay.suspicious_at == EDITED_AT + 4 * HOUR
        assert (replay.close_reason, replay.closed_at) == (CloseReason.REVERTED, EDITED_AT + 7 * HOUR)

    @parameterized.expand(
        [
            param("alert_before_the_rollback", errors_from_hour=3, found=1, unnecessary=0, lead_times=[2.5]),
            param("no_alert", errors_from_hour=99, found=0, unnecessary=0, lead_times=[]),
        ]
    )
    def test_the_summary_counts_a_bad_case_found_before_its_rollback(
        self, _: str, errors_from_hour: int, found: int, unnecessary: int, lead_times: list[float]
    ) -> None:
        candidates = find_candidates([ROLLED_BACK], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)

        results = run_backtest(candidates, {1: ROLLED_BACK}, _data(errors_from_hour), DEFAULT_PARAMETERS)
        summary = summarize(results, candidates, EDITED_AT, EDITED_AT + timedelta(weeks=1))["by_condition_match"]

        assert summary["none"] | {"alerts_to_review": None} == {
            "bad_cases_found": found,
            "bad_cases_missed": 1 - found,
            "found_share": float(found),
            "unnecessary_alerts": unnecessary,
            "unnecessary_alerts_per_week": float(unnecessary),
            "alerts_on_doubtful_cases": 0,
            "alerts_on_unlabeled_rollbacks": 0,
            "lead_time_hours_median": lead_times[0] if lead_times else None,
            "lead_time_hours": lead_times,
            "alerts_to_review": None,
        }


class TestSummary(SimpleTestCase):
    def test_a_rollout_in_steps_with_one_rollback_is_one_bad_case(self) -> None:
        history = _history(
            (None, _flag(0), None),
            (timedelta(0), _flag(10), None),
            (timedelta(hours=3), _flag(50), None),
            (ROLLBACK_AT - EDITED_AT, _flag(50, active=False), None),
        )
        candidates = find_candidates([history], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)
        data = _data(errors_from_hour=1)
        # The second step reads the same counts, so only its window alerts before the rollback.
        data = dataclasses.replace(
            data, windows={**data.windows, "entry-2": dataclasses.replace(data.windows["entry-1"], exposure=())}
        )

        results = run_backtest(candidates, {1: history}, data, DEFAULT_PARAMETERS)
        summary = summarize(results, candidates, EDITED_AT, EDITED_AT + timedelta(weeks=1))

        assert (summary["rollbacks"], summary["labels"]["bad"]) == (1, 1)
        assert {
            key: summary["by_condition_match"]["none"][key]
            for key in ("bad_cases_found", "bad_cases_missed", "unnecessary_alerts")
        } == {"bad_cases_found": 1, "bad_cases_missed": 0, "unnecessary_alerts": 0}

    def test_an_unnecessary_alert_points_at_the_window_that_raised_it(self) -> None:
        history = _history(
            (None, _flag(0), None),
            (timedelta(0), _flag(10), None),
            (timedelta(hours=3), _flag(50), None),
            (ROLLBACK_AT - EDITED_AT, _flag(50, active=False), RollbackReason.PLANNED),
        )
        candidates = find_candidates([history], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS)
        data = _data(errors_from_hour=1)
        # Only the second step reads counts that alert.
        data = dataclasses.replace(
            data,
            windows={
                "entry-1": dataclasses.replace(data.windows["entry-1"], exposure=()),
                "entry-2": data.windows["entry-1"],
            },
        )

        results = run_backtest(candidates, {1: history}, data, DEFAULT_PARAMETERS)
        summary = summarize(results, candidates, EDITED_AT, EDITED_AT + timedelta(weeks=1))["by_condition_match"]

        assert (summary["none"]["unnecessary_alerts"], summary["none"]["alerts_to_review"]) == (1, ["entry-2"])


class TestLabelWindow(SimpleTestCase):
    @parameterized.expand(
        [
            param("new_errors_stop", new_errors=(30, 0), reason=None, expected=Label.BAD),
            param("new_errors_go_on", new_errors=(30, 30), reason=None, expected=Label.NOT_BAD),
            param("too_few_errors", new_errors=(1, 0), reason=None, expected=Label.DOUBTFUL),
            param("planned_rollback", new_errors=(30, 0), reason=RollbackReason.PLANNED, expected=Label.NOT_BAD),
            param("answered_errors", new_errors=(0, 0), reason=RollbackReason.ERRORS, expected=Label.BAD),
        ]
    )
    def test_label(self, _: str, new_errors: tuple[int, int], reason: RollbackReason | None, expected: Label) -> None:
        window = _window()
        assert window.rollback is not None
        window = dataclasses.replace(window, rollback=dataclasses.replace(window.rollback, reason=reason))

        labeled = label_window(window, _data(errors_from_hour=99, new_errors=new_errors), DEFAULT_PARAMETERS)

        assert labeled is not None and labeled[0] == expected

    @parameterized.expand(
        [
            param("same_drop_in_earlier_weeks", errors=(100, 50), earlier=(100, 50), expected=Label.NOT_BAD),
            param("drop_back_to_earlier_weeks", errors=(100, 50), earlier=(50, 50), expected=Label.BAD),
            param("smaller_rise_than_earlier_weeks", errors=(50, 60), earlier=(100, 200), expected=Label.NOT_BAD),
            # A large team clears `drop_z` with a dip too small to come from the rollback.
            param(
                "large_team_dip_below_the_relative_drop",
                errors=(100_000, 95_000),
                earlier=(50_000, 50_000),
                expected=Label.NOT_BAD,
                active=1_000_000,
            ),
        ]
    )
    def test_a_team_rate_drop_counts_against_the_same_hours_of_earlier_weeks(
        self, _: str, errors: tuple[int, int], earlier: tuple[int, int], expected: Label, active: int = PEOPLE
    ) -> None:
        rollback_hour = EDITED_AT + int((ROLLBACK_AT - EDITED_AT) / HOUR) * HOUR
        starts = [EDITED_AT + hour * HOUR for hour in range(14)]
        actor = ActorHours(
            group_type_index=None,
            hours={start: HourErrors(active=active, with_errors=errors[start >= rollback_hour]) for start in starts},
            baseline={
                start: BaselineHour(
                    start=start,
                    weeks=(
                        HourErrors(active=active, with_errors=earlier[start >= rollback_hour]),
                        HourErrors(active=active, with_errors=earlier[start >= rollback_hour] + 5),
                    ),
                )
                for start in starts
            },
            days=frozenset({EDITED_AT.replace(hour=0)}),
        )
        data = dataclasses.replace(_data(errors_from_hour=99, new_errors=(30, 30)), actors=(actor,))

        labeled = label_window(_window(), data, DEFAULT_PARAMETERS)

        assert labeled is not None and labeled[0] == expected

    def test_a_quick_rollback_compares_as_many_hours_on_both_sides(self) -> None:
        history = _history(
            (None, _flag(10), None),
            (timedelta(0), _flag(25), None),
            (timedelta(hours=1, minutes=30), _flag(25, active=False), None),
        )
        [window] = find_candidates([history], EDITED_AT, EDITED_AT + timedelta(days=1), DEFAULT_PARAMETERS).windows
        errors = tuple(
            ErrorBucket(
                start=EDITED_AT + hour * HOUR,
                in_bucket=ErrorCounts(with_errors=0, with_new_errors=20 if hour == 0 else 4, by_variant={}),
                since_edit=ErrorCounts(with_errors=0, with_new_errors=0, by_variant={}),
            )
            for hour in (0, *range(2, 10))
        )
        data = dataclasses.replace(
            _data(errors_from_hour=99), windows={"entry-1": WindowData(exposure=(), errors=errors, last_values=None)}
        )

        labeled = label_window(window, data, DEFAULT_PARAMETERS)

        assert labeled is not None
        assert (labeled[0], labeled[1].hours, labeled[1].new_errors_before, labeled[1].new_errors_after) == (
            Label.BAD,
            1,
            20,
            4,
        )

    def test_no_label_before_the_data_covers_the_span_after_the_rollback(self) -> None:
        assert (
            label_window(_window(), _data(errors_from_hour=99, until=timedelta(hours=10)), DEFAULT_PARAMETERS) is None
        )


class TestDataFile(SimpleTestCase):
    def test_the_data_reads_back_as_it_was_written(self) -> None:
        data = dataclasses.replace(
            _data(errors_from_hour=3),
            actors=tuple(
                ActorHours(
                    group_type_index=kind,
                    hours={EDITED_AT: HourErrors(active=10, with_errors=1)},
                    baseline={EDITED_AT: BaselineHour(start=EDITED_AT, weeks=(HourErrors(active=9, with_errors=0),))},
                    days=frozenset({EDITED_AT.replace(hour=0)}),
                )
                for kind in (None, 0)
            ),
        )

        assert load_data(dump_data(data)) == data


class TestWatchedEdit(SimpleTestCase):
    @parameterized.expand(
        [
            param(
                "rollout_of_one_condition",
                before=_flag(100, 10),
                after=_flag(100, 50),
                enables=False,
                positions=[1],
                earlier=[0],
            ),
            param("enabling", before=_flag(100, 10, active=False), after=_flag(100, 10), enables=True, positions=[]),
            param(
                "more_conditions_than_the_limit",
                before=_flag(*[100] * 100, 10),
                after=_flag(*[100] * 100, 50),
                enables=False,
                positions=[],
            ),
            param(
                "new_split",
                before=_flag(100, 10, variants=[{"key": "a", "rollout_percentage": 100}]),
                after=_flag(
                    100,
                    50,
                    variants=[{"key": "a", "rollout_percentage": 50}, {"key": "b", "rollout_percentage": 50}],
                ),
                enables=False,
                positions=[],
            ),
        ]
    )
    def test_watches_the_conditions_whose_people_the_edit_moves(
        self,
        _: str,
        before: FlagExposureConfig,
        after: FlagExposureConfig,
        enables: bool,
        positions: list[int],
        earlier: list[int] | None = None,
    ) -> None:
        edit = watched_edit(
            edit_id="edit",
            edited_at=EDITED_AT,
            before=before,
            after=after,
            change=classify_exposure_change(before=before, after=after),
        )

        groups = (after.filters or {})["groups"]
        assert edit.enables == enables
        assert edit.conditions == tuple(
            WatchedCondition(
                position=position,
                properties=tuple(groups[position]["properties"]),
                earlier_at_full_rollout=tuple(tuple(groups[index]["properties"]) for index in earlier or ()),
            )
            for position in positions
        )


def _reason_context(reason: RollbackReason, direction: str) -> dict[str, Any]:
    return {"rollback_reason": reason, "rollback_reason_note": None, "exposure_direction": direction}


class TestFlagHistories(BaseTest):
    def _log(self, flag: FeatureFlag, activity: str, at: datetime, detail: dict[str, Any]) -> None:
        entry = ActivityLog.objects.create(
            team_id=self.team.pk, scope="FeatureFlag", item_id=str(flag.pk), activity=activity, detail=detail
        )
        ActivityLog.objects.filter(pk=entry.pk).update(created_at=at)

    def test_undoes_the_entries_from_the_newest_back_to_the_creation(self) -> None:
        filters_at: dict[int, dict[str, Any]] = {
            rollout: {"groups": [{"properties": [], "rollout_percentage": rollout}]} for rollout in (10, 25)
        }
        flag = FeatureFlag.objects.create(
            team=self.team, key="new-checkout:deleted:1", filters=filters_at[25], active=True, deleted=True
        )
        # Creating the row logs an entry of its own, now.
        ActivityLog.objects.filter(team_id=self.team.pk, item_id=str(flag.pk)).delete()
        self._log(flag, "created", EDITED_AT, {"changes": None, "name": "new-checkout"})
        self._log(
            flag,
            "updated",
            EDITED_AT + HOUR,
            {
                "changes": [{"field": "filters", "before": filters_at[10], "after": filters_at[25]}],
                # A reason sent with an edit that raised exposure answers no rollback.
                "context": _reason_context(RollbackReason.ERRORS, "raises"),
            },
        )
        # A bulk delete renames the flag and logs no change.
        self._log(
            flag,
            "deleted",
            EDITED_AT + 2 * HOUR,
            {"changes": [], "name": "new-checkout", "context": _reason_context(RollbackReason.PLANNED, "lowers")},
        )

        [history] = flag_histories(self.team.pk, EDITED_AT - HOUR)

        assert [
            (version.since, (version.config.key, version.config.deleted, version.config.filters))
            if version.config
            else (version.since, None)
            for version in history.versions
        ] == [
            (None, None),
            (EDITED_AT, ("new-checkout", False, filters_at[10])),
            (EDITED_AT + HOUR, ("new-checkout", False, filters_at[25])),
            (EDITED_AT + 2 * HOUR, ("new-checkout:deleted:1", True, filters_at[25])),
        ]
        assert [version.rollback_reason for version in history.versions] == [None, None, None, RollbackReason.PLANNED]

    def test_a_byte_budget_leaves_out_the_oldest_entries_that_change_the_config(self) -> None:
        filters_at: dict[int, dict[str, Any]] = {
            rollout: {"groups": [{"properties": [], "rollout_percentage": rollout}]} for rollout in (10, 25, 50)
        }
        flag = FeatureFlag.objects.create(team=self.team, key="new-checkout", filters=filters_at[50], active=True)
        # Creating the row logs an entry of its own, now.
        ActivityLog.objects.filter(team_id=self.team.pk, item_id=str(flag.pk)).delete()
        # Random hex compresses poorly, so the oldest entry stays over the budget as stored.
        self._log(
            flag,
            "updated",
            EDITED_AT,
            {
                "changes": [{"field": "filters", "before": filters_at[10], "after": filters_at[25]}],
                "name": secrets.token_hex(32_000),
            },
        )
        self._log(
            flag,
            "updated",
            EDITED_AT + HOUR,
            {"changes": [{"field": "filters", "before": filters_at[25], "after": filters_at[50]}]},
        )
        # An entry that changes no field of the config stays out of the read, and so out of the budget.
        self._log(
            flag,
            "updated",
            EDITED_AT + 2 * HOUR,
            {"changes": [{"field": "name", "before": "", "after": secrets.token_hex(32_000)}]},
        )

        [history] = flag_histories(self.team.pk, EDITED_AT - HOUR, max_detail_bytes=10_000)

        assert [(version.since, version.config and version.config.filters) for version in history.versions] == [
            (None, filters_at[25]),
            (EDITED_AT + HOUR, filters_at[50]),
        ]


class TestCountOnly(BaseTest):
    def _flag_with_history(self, key: str, rollouts: Sequence[int]) -> FeatureFlag:
        filters = [{"groups": [{"properties": [], "rollout_percentage": rollout}]} for rollout in rollouts]
        flag = FeatureFlag.objects.create(team=self.team, key=key, filters=filters[-1], active=False)
        # Creating the row logs an entry of its own, now.
        ActivityLog.objects.filter(team_id=self.team.pk, item_id=str(flag.pk)).delete()
        changes: list[list[dict[str, Any]]] = [
            [{"field": "filters", "before": before, "after": after}] for before, after in itertools.pairwise(filters)
        ]
        changes.append([{"field": "active", "before": True, "after": False}])
        for hour, change in enumerate(changes):
            entry = ActivityLog.objects.create(
                team_id=self.team.pk,
                scope="FeatureFlag",
                item_id=str(flag.pk),
                activity="updated",
                detail={"changes": change},
            )
            ActivityLog.objects.filter(pk=entry.pk).update(created_at=EDITED_AT + 3 * hour * HOUR)
        return flag

    def test_counts_one_rollback_for_a_rollout_in_steps_and_leaves_out_flags_of_other_products(self) -> None:
        self._flag_with_history("new-checkout", [10, 25, 50])
        owned = self._flag_with_history("beta-feature", [10, 25])
        EarlyAccessFeature.objects.create(team=self.team, name="f", stage="beta", feature_flag=owned)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            call_command(
                "backtest_flag_windows",
                "--team-id",
                str(self.team.pk),
                "--start",
                (EDITED_AT - HOUR).isoformat(),
                "--end",
                (EDITED_AT + timedelta(days=1)).isoformat(),
                "--output",
                str(output),
                "--count-only",
                stdout=io.StringIO(),
            )
            report = json.loads(output.read_text())

        assert {key: report[key] for key in ("windows", "rollbacks", "excluded_flags")} == {
            "windows": 2,
            "rollbacks": 1,
            "excluded_flags": 1,
        }


class TestFetchData(ClickhouseTestMixin, BaseTest):
    def test_reads_the_hours_of_each_window_from_its_edit_on(self) -> None:
        create_person(team=self.team, distinct_ids=["person"])
        for event, minutes, properties in (
            ("$pageview", -30, {"$feature/new-checkout": False}),
            ("$pageview", 30, {"$feature/new-checkout": True}),
            ("$exception", 90, {"$feature/new-checkout": True}),
        ):
            _create_event(
                team=self.team,
                event=event,
                distinct_id="person",
                timestamp=EDITED_AT + timedelta(minutes=minutes),
                properties=properties,
            )
        flush_persons_and_events()

        data = fetch_data(self.team, [_window()], DEFAULT_PARAMETERS, now=EDITED_AT + timedelta(days=3))

        window = data.windows["entry-1"]
        assert [(bucket.start, bucket.since_edit.exposed) for bucket in window.exposure] == [
            (EDITED_AT, 1),
            (EDITED_AT + HOUR, 1),
        ]
        assert [(bucket.start, bucket.in_bucket.with_errors) for bucket in window.errors] == [(EDITED_AT + HOUR, 1)]
        assert data.actor(None).hours[EDITED_AT + HOUR].with_errors == 1
        assert data.until == EDITED_AT + timedelta(days=3)

    def test_a_rerun_reads_what_the_earlier_data_lacks(self) -> None:
        create_person(team=self.team, distinct_ids=["person"])
        _create_event(
            team=self.team,
            event="$exception",
            distinct_id="person",
            timestamp=EDITED_AT + timedelta(minutes=90),
            properties={"$feature/new-checkout": True},
        )
        flush_persons_and_events()
        now = EDITED_AT + timedelta(days=3)
        data = fetch_data(self.team, [_window()], DEFAULT_PARAMETERS, now=now)
        # The days that groups hold say nothing of the persons, and a last value query that failed runs again. The
        # empty exposure shows whether the rerun read the exposure again.
        earlier = dataclasses.replace(
            data,
            windows={"entry-1": dataclasses.replace(data.windows["entry-1"], exposure=(), last_values=None)},
            actors=(ActorHours(group_type_index=0, hours={}, baseline={}, days=data.actor(None).days),),
        )

        again = fetch_data(self.team, [_window()], DEFAULT_PARAMETERS, now=now, earlier=earlier)

        assert again.windows["entry-1"].last_values is not None
        assert again.windows["entry-1"].exposure == ()
        assert again.actor(None).hours[EDITED_AT + HOUR].with_errors == 1

    def test_data_read_with_another_sample_is_refused(self) -> None:
        earlier = BacktestData(team_id=self.team.pk, windows={}, actors=(), until=EDITED_AT, sample_one_in=16)

        with self.assertRaisesRegex(ValueError, "one in 16"):
            fetch_data(self.team, [_window()], DEFAULT_PARAMETERS, now=EDITED_AT, earlier=earlier)

    def test_an_edit_whose_queries_run_out_of_time_is_skipped_and_not_read_again(self) -> None:
        window = _window()
        slow_edit = dataclasses.replace(window.edit, id="slow")
        slow = dataclasses.replace(window, window=dataclasses.replace(window.window, edit=slow_edit))
        read = exposure_by_bucket

        def exposure_or_timeout(
            team: Team, edits: Sequence[WatchedEdit], *args: Any, **kwargs: Any
        ) -> dict[str, list[ExposureBucket]]:
            if any(edit.id == "slow" for edit in edits):
                raise ClickHouseQueryTimeOut()
            return read(team, edits, *args, **kwargs)

        now = EDITED_AT + timedelta(days=3)
        with patch(f"{WindowData.__module__}.exposure_by_bucket", side_effect=exposure_or_timeout):
            data = fetch_data(self.team, [window, slow], DEFAULT_PARAMETERS, now=now)
        # The queries of the slow edit fit now, so the rerun would read it if it read the skipped edits again.
        rerun = fetch_data(self.team, [window, slow], DEFAULT_PARAMETERS, now=now, earlier=data)

        assert (set(data.windows), set(rerun.windows), rerun.skipped) == (
            {window.edit.id},
            {window.edit.id},
            frozenset({"slow"}),
        )
