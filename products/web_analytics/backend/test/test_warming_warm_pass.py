import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, call, patch

from django.test import SimpleTestCase, override_settings
from django.utils.dateparse import parse_datetime

from parameterized import parameterized

from posthog.clickhouse.query_tagging import get_query_tags, tag_queries
from posthog.exceptions import ClickHouseAtCapacity
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models import Team
from posthog.models.instance_setting import override_instance_config
from posthog.query_cache import EntryFreshness
from posthog.scheduling.jitter import deterministic_offset

from products.web_analytics.backend.hogql_queries.web_analytics_query_runner import WebAnalyticsQueryRunner
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import is_background_warming_request
from products.web_analytics.backend.warming import warm_pass
from products.web_analytics.backend.warming.replay_runner import ReplayPlan

LOG = logging.getLogger(__name__)


_WaitResult = tuple[set[Future[str]], set[Future[str]]]


def _warm(queries: list[dict], *, mode: str = "full", release_window: timedelta = timedelta(0)) -> dict:
    return warm_pass.warm_queries(LOG, mode, queries, release_window=release_window)


class TestWarmQueries(BaseTest):
    @parameterized.expand(
        [
            # A raw-path (not lazy-eligible) shape below the demand bar must not
            # replay: an expensive ineligible shape would otherwise become an
            # hourly background scan outside the tenant's request throttles.
            ("raw_low_demand_skipped", False, 2, [], False, 0),
            ("raw_high_demand_warms", False, 10, [], False, 1),
            ("lazy_low_demand_warms", True, 2, [], False, 1),
            # A preset shape gets a lower raw floor, not a bypass: a preset with a
            # conversion goal is raw-only, so at the demand floor it would never warm.
            ("preset_raw_at_lower_floor_warms", False, 2, ["abc123"], True, 1),
            ("preset_raw_below_lower_floor_skipped", False, 1, ["abc123"], True, 0),
            # Raw replays are not shared across variants, so a tagged sibling must not
            # lower the bar for an untagged representative.
            ("preset_raw_untagged_representative_keeps_full_floor", False, 2, ["abc123"], False, 0),
        ]
    )
    def test_raw_replays_keep_higher_demand_bar(
        self,
        _name: str,
        lazy_eligible: bool,
        representative_query_count: int,
        preset_ids: list[str],
        representative_preset_tagged: bool,
        expected_runs: int,
    ) -> None:
        runner = MagicMock()
        runner.get_cache_key.return_value = f"key-{_name}"
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=lazy_eligible),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
        ):
            mock_cm.return_value.freshness.return_value = None
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": []},
                        # Shape-wide sum is deliberately high: the raw guard must
                        # read the representative's own count, so a high sum can't
                        # promote a rarely-run expensive variant.
                        "query_count": 999,
                        "representative_query_count": representative_query_count,
                        "normalized_query_hash": "h",
                        "preset_ids": preset_ids,
                        "representative_preset_tagged": representative_preset_tagged,
                    }
                ],
            )

        self.assertEqual(runner.run.call_count, expected_runs)

    @parameterized.expand(
        [
            ("predictive_unlikely_skipped", 100, 0.05, 0),
            ("predictive_likely_warms", 100, 0.5, 1),
            ("predictive_unscored_warms", 100, None, 1),
            ("current_unlikely_still_warms", 0, 0.05, 1),
        ]
    )
    def test_model_only_gates_the_predictive_arm(
        self, _name: str, rollout_percent: int, probability: float | None, expected_runs: int
    ) -> None:
        runner = MagicMock(spec=WebAnalyticsQueryRunner)
        runner.get_cache_key.return_value = f"key-{_name}"
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
            override_settings(WEB_ANALYTICS_PREDICTIVE_WARMING_ROLLOUT_PERCENT=rollout_percent),
            patch.object(warm_pass._TeamDemand, "request_probability", return_value=probability),
        ):
            mock_cm.return_value.freshness.return_value = None
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": []},
                        "query_count": 5,
                        "representative_query_count": 5,
                        "normalized_query_hash": "h",
                    }
                ],
            )

        self.assertEqual(runner.run.call_count, expected_runs)

    def test_raw_preset_replays_are_budgeted_per_team(self) -> None:
        # Valid preset ids prove membership, not that the query matches the preset, so
        # without the budget a team member could tag arbitrary expensive raw-only shapes
        # and have every one replayed hourly.
        runner = MagicMock()
        runner.get_cache_key.side_effect = lambda: f"key-{runner.get_cache_key.call_count}"
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=False),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
            patch("products.web_analytics.backend.warming.warm_pass.PRESET_LANE_MAX_RAW_SHAPES_PER_TEAM", 2),
        ):
            mock_cm.return_value.freshness.return_value = None
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": [{"key": str(i)}]},
                        "query_count": 999,
                        "representative_query_count": 999,
                        "normalized_query_hash": f"h{i}",
                        "preset_ids": ["abc123"],
                        "representative_preset_tagged": True,
                    }
                    for i in range(3)
                ],
            )

        self.assertEqual(runner.run.call_count, 2)

    @parameterized.expand(
        [
            # The dagster CH user's simultaneous-query cap is shared with other
            # Dagster jobs, so co-tenant bursts hit the warmer as AtCapacity for
            # a few seconds. A transient burst must be retried (deferring every
            # affected shape a whole hour), while sustained
            # saturation must still fail after the bounded retries — unbounded
            # retrying would wedge every worker thread against a hard cap.
            ("transient_202_recovers", [ClickHouseAtCapacity(), None], 2, False),
            (
                "persistent_202_fails",
                [ClickHouseAtCapacity(), ClickHouseAtCapacity(), ClickHouseAtCapacity()],
                3,
                True,
            ),
        ]
    )
    def test_at_capacity_retries_bounded(
        self, _name: str, run_side_effect: list, expected_runs: int, expect_failure: bool
    ) -> None:
        runner = MagicMock()
        runner.get_cache_key.return_value = f"key-{_name}"
        runner.run.side_effect = run_side_effect
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
            patch("products.web_analytics.backend.warming.warm_pass.time.sleep") as mock_sleep,
            patch("products.web_analytics.backend.warming.warm_pass.capture_exception") as mock_capture,
        ):
            mock_cm.return_value.freshness.return_value = None
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": []},
                        "query_count": 10,
                        "representative_query_count": 10,
                        "normalized_query_hash": "h",
                    }
                ],
            )

        self.assertEqual(runner.run.call_count, expected_runs)
        self.assertEqual(mock_sleep.call_count, expected_runs - 1)
        self.assertEqual(mock_capture.called, expect_failure)

    @parameterized.expand(
        [
            # A churned team surfaces as a DoesNotExist from get_cache_key (the
            # team-extension FK). That must be a quiet skip, not a logged failure
            # plus an error-tracking event per churned team — which spammed
            # tracebacks in prod. But DoesNotExist alone isn't proof the team is
            # gone — other models raise it too (a cohort filter whose cohort was
            # deleted) — so for a live team it must still report, as must any
            # other error.
            ("churned_team_does_not_exist", Team.DoesNotExist, False, 0),
            ("live_team_other_model_does_not_exist", Team.DoesNotExist, True, 1),
            ("genuine_failure", RuntimeError, True, 1),
        ]
    )
    def test_churned_team_skipped_but_real_failure_reported(
        self, _name: str, raised: type[Exception], team_exists: bool, expected_capture_calls: int
    ) -> None:
        runner = MagicMock()
        runner.get_cache_key.side_effect = raised("boom")
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.capture_exception") as mock_capture,
            # Pinned because pool worker threads hold their own DB connections and
            # can't see this TestCase's uncommitted team row.
            patch("products.web_analytics.backend.warming.warm_pass._team_still_exists", return_value=team_exists),
        ):
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": []},
                        "query_count": 5,
                        "representative_query_count": 5,
                        "normalized_query_hash": "h",
                    }
                ],
            )

        self.assertEqual(mock_capture.call_count, expected_capture_calls)
        self.assertEqual(runner.run.call_count, 0)

    @parameterized.expand(
        [
            # Mode gates on the cache entry (warm/cold discriminator). Inverting
            # either condition is a real operational hazard: backfill re-running
            # the warm set repeats the hours-long cold rebuild the mode exists to
            # avoid, and refresh cold-building defeats its cheap-pass purpose.
            ("full_runs_cold", "full", False, 1),
            ("refresh_skips_cold", "refresh", False, 0),
            ("refresh_runs_warm_stale", "refresh", True, 1),
            ("backfill_runs_cold", "backfill", False, 1),
            ("backfill_skips_warm", "backfill", True, 0),
        ]
    )
    def test_mode_gates_on_warm_state(self, _name: str, mode: str, has_entry: bool, expected_runs: int) -> None:
        runner = MagicMock()
        runner.get_cache_key.return_value = f"key-{_name}"
        runner._is_stale.return_value = True
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
        ):
            freshness = EntryFreshness(last_refresh="2026-07-01T00:00:00Z") if has_entry else None
            mock_cm.return_value.freshness.return_value = freshness
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": []},
                        "query_count": 5,
                        "representative_query_count": 5,
                        "normalized_query_hash": "h",
                    }
                ],
                mode=mode,
            )

        self.assertEqual(runner.run.call_count, expected_runs)

    @parameterized.expand(
        [
            # A dead ClickHouse node can block every pool thread in a socket
            # read forever: nothing completes, the run wedges, and mutual
            # exclusion starves every later scheduled tick (observed in prod as
            # a silent pod needing manual termination). With queued work beyond
            # the in-flight set the pass must hard-exit so Dagster records a
            # failure and the next tick recovers. A quiet tail with only the
            # in-flight remainder pending is a legitimate slow straggler and
            # must NOT exit.
            # One silent window with queued work is definitive; a quiet tail
            # gets WARMING_TAIL_STALL_WINDOWS before the same verdict — a
            # single slow straggler survives, a fully wedged tail cannot spin
            # forever (greptile P1: the old tail branch looped indefinitely).
            ("stall_with_queued_work_exits", 10, 1, True),
            ("slow_tail_one_window_keeps_waiting", 3, 1, False),
            ("wedged_tail_exits_after_windows", 3, warm_pass.WARMING_TAIL_STALL_WINDOWS, True),
        ]
    )
    def test_stalled_pass_fails_fast_instead_of_wedging(
        self, _name: str, n_shapes: int, empty_windows: int, expect_exit: bool
    ) -> None:
        class _Exited(BaseException):
            pass

        runner = MagicMock()
        runner.get_cache_key.side_effect = lambda: f"key-{runner.get_cache_key.call_count}"
        real_wait = warm_pass.wait
        calls = {"n": 0}

        def fake_wait(pending: set, timeout: float | None = None, return_when: str = "ALL_COMPLETED") -> _WaitResult:
            calls["n"] += 1
            if calls["n"] <= empty_windows:
                return set(), pending
            return real_wait(pending, timeout=5, return_when=return_when)

        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
            patch("products.web_analytics.backend.warming.warm_pass.wait", side_effect=fake_wait),
            patch("products.web_analytics.backend.warming.warm_pass.os._exit", side_effect=_Exited) as mock_exit,
        ):
            mock_cm.return_value.freshness.return_value = None
            shapes = [
                {
                    "team_id": self.team.pk,
                    "query_json": {"kind": "WebOverviewQuery", "properties": [], "n": i},
                    "query_count": 5,
                    "representative_query_count": 5,
                    "normalized_query_hash": f"h{i}",
                }
                for i in range(n_shapes)
            ]
            if expect_exit:
                with self.assertRaises(_Exited):
                    _warm(shapes)
            else:
                _warm(shapes)

        self.assertEqual(mock_exit.called, expect_exit)
        if not expect_exit:
            self.assertEqual(runner.run.call_count, n_shapes)

    def test_crawling_pass_fails_at_deadline(self) -> None:
        # A pass that completes one shape per stall window never trips the
        # no-progress guard, but crawling like that holds the job's single run
        # slot indefinitely and blocks every scheduled tick. It must fail at
        # the pass deadline via a clean WarmingPassDeadlineExceeded (in-flight shapes are
        # healthy, so no hard exit).
        class _Exited(BaseException):
            pass

        runner = MagicMock()
        runner.get_cache_key.side_effect = lambda: f"key-{runner.get_cache_key.call_count}"
        real_wait = warm_pass.wait
        fake_time = SimpleNamespace(now=0.0)
        fake_time.monotonic = lambda: fake_time.now
        fake_time.sleep = lambda _s: None
        wait_timeouts: list[float | None] = []

        def fake_wait(pending: set, timeout: float | None = None, return_when: str = "ALL_COMPLETED") -> _WaitResult:
            wait_timeouts.append(timeout)
            fake_time.now += 10000.0
            first = next(iter(pending))
            real_wait({first}, timeout=5)
            return {first}, pending - {first}

        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
            patch("products.web_analytics.backend.warming.warm_pass.wait", side_effect=fake_wait),
            patch("products.web_analytics.backend.warming.warm_pass.time", new=fake_time),
            patch("products.web_analytics.backend.warming.warm_pass.os._exit", side_effect=_Exited) as mock_exit,
        ):
            mock_cm.return_value.freshness.return_value = None
            shapes = [
                {
                    "team_id": self.team.pk,
                    "query_json": {"kind": "WebOverviewQuery", "properties": [], "n": i},
                    "query_count": 5,
                    "representative_query_count": 5,
                    "normalized_query_hash": f"h{i}",
                }
                for i in range(3)
            ]
            with self.assertRaises(warm_pass.WarmingPassDeadlineExceeded):
                _warm(shapes)

        self.assertFalse(mock_exit.called)
        # Retrying would reset the deadline clock and hold the schedule slot
        # for another full deadline per attempt.
        # The wait is truncated to the remaining deadline (second window has
        # only 800s left of the 10800s budget), so a quiet window cannot
        # overshoot the deadline by a full stall timeout.
        self.assertEqual(wait_timeouts[0], warm_pass.WARMING_STALL_TIMEOUT_SECONDS)
        self.assertEqual(wait_timeouts[1], 800.0)

    def test_staleness_evaluated_on_jitter_aged_entry(self) -> None:
        # Shapes warmed together go stale together (fixed threshold), so a bulk
        # pass turns into a synchronized expiry storm hours later. The warmer
        # must evaluate staleness on the entry aged by the shape's deterministic
        # offset — warming early diffuses the cohort. If the jitter is dropped,
        # a boundary-fresh entry skips instead of warming and storms return.
        runner = MagicMock()
        runner.get_cache_key.return_value = "key-jitter"
        real_last_refresh = parse_datetime("2026-07-01T00:00:00Z")
        # Stale only if judged on a timestamp older than the true one, i.e.
        # exactly when the jitter aged it.
        runner._is_stale.side_effect = lambda last_refresh: last_refresh < real_last_refresh
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
        ):
            mock_cm.return_value.freshness.return_value = EntryFreshness(last_refresh="2026-07-01T00:00:00Z")
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": []},
                        "query_count": 5,
                        "representative_query_count": 5,
                        # crc32("h") % 3600 is nonzero, so the aged timestamp is
                        # strictly older than the true one.
                        "normalized_query_hash": "h",
                    }
                ],
            )

        self.assertEqual(runner.run.call_count, 1)
        # Forcing matters: run()'s default mode re-checks staleness against the
        # true last_refresh and would return the fresh cached response, turning
        # the early warm into a silent no-op.
        self.assertEqual(runner.run.call_args.kwargs.get("execution_mode"), ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

    @parameterized.expand([("released", False, 2), ("cancelled", True, 1), ("cancelled_backlog", True, 3)])
    def test_release_window_delays_work_and_cancellation_wakes_workers(
        self, _name: str, cancel: bool, shape_count: int
    ) -> None:
        early_team = Team.objects.create(id=987655, organization=self.organization, name="early release")
        late_team = Team.objects.create(id=987654, organization=self.organization, name="late release")
        window = timedelta(minutes=10)
        early_delay = deterministic_offset(str(early_team.pk), window).total_seconds()
        late_delay = deterministic_offset(str(late_team.pk), window).total_seconds()
        self.assertLess(0, early_delay)
        self.assertLess(early_delay, late_delay)
        clock = SimpleNamespace(now=0.0)
        entered = threading.Event()
        stop = threading.Event()
        finish_worker = threading.Event()
        waits: list[float] = []
        real_wait = warm_pass.wait

        class ControlledRelease:
            def wait(self, timeout: float) -> bool:
                waits.append(timeout)
                entered.set()
                if cancel:
                    stop.wait()
                    finish_worker.wait()
                    return True
                clock.now += timeout
                return False

            def set(self) -> None:
                stop.set()

        def wait_for_work(
            pending: set[Future[str]], timeout: float | None = None, return_when: str = "ALL_COMPLETED"
        ) -> _WaitResult:
            if cancel and return_when == "FIRST_COMPLETED":
                self.assertTrue(entered.wait(5))
                raise KeyboardInterrupt()
            if cancel:
                finish_worker.set()
                for future in pending:
                    if not future.cancelled():
                        future.result(timeout=5)
                return real_wait(pending, timeout=0)
            done, remaining = real_wait(pending, timeout=5)
            self.assertFalse(remaining)
            return done, remaining

        try:
            with (
                patch(
                    "products.web_analytics.backend.warming.warm_pass.threading",
                    SimpleNamespace(Lock=threading.Lock, Event=ControlledRelease),
                ),
                patch(
                    "products.web_analytics.backend.warming.warm_pass.time",
                    SimpleNamespace(monotonic=lambda: clock.now),
                ),
                patch("products.web_analytics.backend.warming.warm_pass.wait", side_effect=wait_for_work),
                patch("products.web_analytics.backend.warming.warm_pass.WARMING_QUERIES_COUNTER") as counter,
                patch(
                    "products.web_analytics.backend.warming.warm_pass.os._exit",
                    side_effect=AssertionError("unexpected exit"),
                ),
                override_instance_config("WEB_ANALYTICS_WARMING_SHARD_THREADS", 1),
            ):
                # The early team's shape comes last, so it starts first only if the shapes are sorted by release time.
                shapes = [
                    {"team_id": team.pk, "query_json": {"kind": "WebVitalsQuery"}, "normalized_query_hash": f"h{index}"}
                    for index, team in enumerate([late_team] * (shape_count - 1) + [early_team])
                ]
                if cancel:
                    with self.assertRaises(KeyboardInterrupt):
                        _warm(shapes, release_window=window)
                    counter.labels.assert_not_called()
                    self.assertEqual(waits, [early_delay])
                else:
                    _warm(shapes, release_window=window)
                    self.assertEqual(
                        counter.labels.call_args_list, [call(lane="demand", outcome="unsupported")] * shape_count
                    )
                    # The late team waits only for the part of its offset that the early team's wait did not cover.
                    self.assertEqual(waits, [early_delay, late_delay - early_delay])
                    self.assertEqual(clock.now, late_delay)
        finally:
            stop.set()
            finish_worker.set()

    def test_cancellation_drains_or_exits_within_grace(self) -> None:
        # Cancellation mid-pass must not hand the executor a queue to drain nor
        # hang joining a wedged thread (codex/greptile P1: the with-block exit
        # called shutdown(wait=True) after cancel_futures). Healthy in-flight
        # shapes finish within the grace and the interrupt propagates; wedged
        # ones trigger the hard exit.
        class _Exited(BaseException):
            pass

        release = threading.Event()
        runner = MagicMock()
        runner.get_cache_key.side_effect = lambda: f"key-{runner.get_cache_key.call_count}"
        runner.run.side_effect = lambda **kwargs: release.wait(10)

        real_wait = warm_pass.wait
        calls = {"n": 0}

        def interrupting_wait(pending: set, timeout: float | None = None, return_when: str = "") -> _WaitResult:
            calls["n"] += 1
            if calls["n"] == 1 and return_when:
                raise KeyboardInterrupt()
            # The grace-period wait (no return_when) runs for real, shortened.
            return real_wait(pending, timeout=0.2)

        try:
            with (
                patch(
                    "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                    return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
                ),
                patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
                patch("products.web_analytics.backend.warming.warm_pass.wait", side_effect=interrupting_wait),
                patch("products.web_analytics.backend.warming.warm_pass.os._exit", side_effect=_Exited) as mock_exit,
            ):
                mock_cm.return_value.freshness.return_value = None
                with self.assertRaises(_Exited):
                    _warm(
                        [
                            {
                                "team_id": self.team.pk,
                                "query_json": {"kind": "WebOverviewQuery", "properties": []},
                                "query_count": 5,
                                "representative_query_count": 5,
                                "normalized_query_hash": "h",
                            }
                        ],
                    )
                assert mock_exit.called
        finally:
            release.set()

    def test_team_ids_and_limit_scope_the_run(self) -> None:
        # A Launchpad run scoped to one team must not warm the fleet: launches
        # are mutually exclusive with the hourly schedule, so an unscoped manual
        # run starves it for the duration.
        other_team = Team.objects.create(organization=self.organization, name="other")
        runner = MagicMock()
        runner.get_cache_key.side_effect = lambda: f"key-{len(runner.mock_calls)}"
        shape = lambda team_id, n: {  # noqa: E731
            "team_id": team_id,
            "query_json": {"kind": "WebOverviewQuery", "properties": [], "n": n},
            "query_count": 5,
            "representative_query_count": 5,
            "normalized_query_hash": f"h{n}",
        }
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
        ):
            mock_cm.return_value.freshness.return_value = None
            _warm(
                warm_pass.scope_queries(
                    [shape(self.team.pk, 1), shape(other_team.pk, 2), shape(self.team.pk, 3), shape(self.team.pk, 4)],
                    mode="full",
                    team_ids=[self.team.pk],
                    limit=2,
                )
            )

        # 3 shapes match the team filter; limit=2 caps it.
        self.assertEqual(runner.run.call_count, 2)

    def test_duplicate_cache_keys_warm_once(self) -> None:
        # Selection groups by raw JSON text, so two encodings of one query can
        # both be selected; replaying both wastes ClickHouse capacity and
        # double-counts warmed outcomes.
        runner = MagicMock()
        runner.get_cache_key.return_value = "same-key"
        with (
            patch(
                "products.web_analytics.backend.warming.replay_runner.build_replay_runner",
                return_value=ReplayPlan(runner=runner, query_json={}, lazy_eligible=True),
            ),
            patch("products.web_analytics.backend.warming.warm_pass.QueryCache") as mock_cm,
        ):
            mock_cm.return_value.freshness.return_value = None
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": []},
                        "normalized_query_hash": "a",
                    },
                    {
                        "team_id": self.team.pk,
                        "query_json": {"properties": [], "kind": "WebOverviewQuery"},
                        "normalized_query_hash": "b",
                    },
                ],
            )

        self.assertEqual(runner.run.call_count, 1)

    def test_reused_threads_do_not_leak_tags_between_shapes(self) -> None:
        # Pool threads are reused and tag_queries merges rather than replaces:
        # without the per-shape reset, tags a previous shape's runner added
        # (client_query_id here) bleed into the next shape's queries.
        leaked: list = []
        calls = {"n": 0}

        def fake_runner_or_none(**kwargs) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                tag_queries(client_query_id="polluted")
            else:
                leaked.append(get_query_tags().client_query_id)
            return None

        shape = {"team_id": self.team.pk, "query_json": {"kind": "WebOverviewQuery", "properties": []}}
        with (
            patch("products.web_analytics.backend.warming.warm_pass.WARMING_SHARD_THREADS", 1),
            patch(
                "products.web_analytics.backend.warming.replay_runner.get_query_runner_or_none",
                side_effect=fake_runner_or_none,
            ),
        ):
            _warm(
                [{**shape, "normalized_query_hash": "a"}, {**shape, "normalized_query_hash": "b"}],
            )

        self.assertEqual(leaked, [None])

    def test_worker_threads_carry_warming_tags(self) -> None:
        # Query tags are thread-local. If tagging moves back to the op thread,
        # pool workers replay untagged and two things silently break: the lazy
        # gate's rollout bypass (buckets stop building for non-enrolled teams)
        # and the selection's self-feedback exclusion.
        seen: list[bool] = []

        def capture_tags(**kwargs) -> None:
            seen.append(is_background_warming_request())
            return None

        with patch(
            "products.web_analytics.backend.warming.replay_runner.get_query_runner_or_none", side_effect=capture_tags
        ):
            _warm(
                [
                    {
                        "team_id": self.team.pk,
                        "query_json": {"kind": "WebOverviewQuery", "properties": []},
                        "normalized_query_hash": "h",
                    }
                ],
            )

        self.assertEqual(seen, [True])

    @patch("products.web_analytics.backend.warming.warm_pass.capture_exception")
    def test_kind_without_runner_is_not_an_error(self, mock_capture: MagicMock) -> None:
        # Selection is by kind prefix, so kinds get_query_runner can't build
        # (WebVitalsQuery) reach the warm op. They must be skipped quietly — as
        # "unsupported", not "failed" — or every hourly run pages Sentry.
        _warm(
            [{"team_id": self.team.pk, "query_json": {"kind": "WebVitalsQuery"}, "normalized_query_hash": "h"}],
        )

        mock_capture.assert_not_called()


class TestTeamDemand(SimpleTestCase):
    NOW = datetime(2026, 11, 18, 10, 30, tzinfo=UTC)

    @parameterized.expand(
        [
            ("read_history", True, {"shape": [datetime(2026, 11, 17, 10, tzinfo=UTC)]}, True, 1),
            ("no_read_history", True, {}, True, 1),
            ("redis_down", True, ConnectionError("down"), False, 1),
            ("recording_off", False, {"shape": [datetime(2026, 11, 17, 10, tzinfo=UTC)]}, False, 0),
        ]
    )
    def test_each_team_loads_its_history_once_and_is_scored_unless_history_is_unavailable(
        self, _name: str, history_available: bool, history: object, scored: bool, expected_loads: int
    ) -> None:
        load = MagicMock(side_effect=history) if isinstance(history, Exception) else MagicMock(return_value=history)
        demand = warm_pass._TeamDemand(now=self.NOW, history_available=history_available)

        with patch("products.web_analytics.backend.warming.warm_pass.shape_read_hours", load):
            with ThreadPoolExecutor(max_workers=8) as pool:
                probabilities = list(pool.map(lambda _: demand.request_probability(1, "shape"), range(16)))

        self.assertEqual({probability is not None for probability in probabilities}, {scored})
        self.assertEqual(load.call_count, expected_loads)
