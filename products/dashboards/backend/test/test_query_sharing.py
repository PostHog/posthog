import json
import asyncio
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import nullcontext
from functools import partial
from threading import Barrier, BoundedSemaphore, Event
from typing import Literal

from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.schema import HogQLQueryResponse

from posthog.hogql.constants import LimitContext
from posthog.hogql.multi_query import SharingQuery
from posthog.hogql.parser import parse_select
from posthog.hogql.query import HogQLQueryExecutor
from posthog.hogql.query_stats import notify_query_started, query_stats_scope, record

from posthog.test.waiting import wait_until

from products.dashboards.backend.constants import MAX_CACHED_TILES_BATCH_SIZE
from products.dashboards.backend.facade.contracts import DashboardQuerySharingTileEvent
from products.dashboards.backend.presentation.query_sharing import DashboardQuerySharingParamsSerializer
from products.dashboards.backend.query_sharing import DashboardQuerySharing
from products.dashboards.backend.query_sharing_debug import DashboardQuerySharingDebug, sharing_debug
from products.dashboards.backend.query_sharing_stream import DashboardQuerySharingStream


class TestDashboardQuerySharing(SimpleTestCase):
    @staticmethod
    def executor(sql: str, barrier: Barrier | Event | None = None) -> Mock:
        executor = Mock(spec=HogQLQueryExecutor)
        executor.query = sql
        executor.team = Mock()
        executor.context = Mock()
        executor.query_type = "HogQLQuery"
        executor.connection_id = None
        executor.send_raw_query = False
        executor.hogql = sql
        executor.clickhouse_settings = None
        executor.limit_context = LimitContext.QUERY
        executor.query_modifiers = None
        executor.limit = None
        executor.offset = None
        executor.execute.return_value = HogQLQueryResponse(results=[(7,)], columns=["n"], types=[("n", "UInt64")])

        def prepare(*, query_id: str, scope_key: str) -> SharingQuery:
            if barrier:
                barrier.wait(timeout=10)
            return SharingQuery(query_id=query_id, query=parse_select(sql), context_key=scope_key, sharing_enabled=True)

        executor.prepare_for_sharing.side_effect = prepare
        return executor

    @parameterized.expand([("success", False), ("shared_failure", True)])
    def test_compatible_queries_share_and_fall_back_independently(self, _name: str, fail: bool) -> None:
        sharing = DashboardQuerySharing(jobs=2, workers=2, match_window_seconds=30)
        barrier = Barrier(2)
        executors = [self.executor("SELECT count() AS n FROM events", barrier) for _ in range(2)]
        diagnostics = [DashboardQuerySharingDebug(tile_id) for tile_id in (11, 22)]
        tiles_told_query_started: set[int] = set()

        def run(index: int) -> HogQLQueryResponse:
            token = sharing_debug.set(diagnostics[index])
            try:
                with query_stats_scope() as stats:
                    stats.query_start_listeners.append(lambda: tiles_told_query_started.add(index))
                    return sharing.execute(executors[index])
            finally:
                sharing_debug.reset(token)

        def run_shared_query() -> HogQLQueryResponse:
            notify_query_started()
            if fail:
                raise ValueError("bad shared query")
            return HogQLQueryResponse(
                results=[(7,)],
                columns=["n"],
                types=[("n", "UInt64")],
                clickhouse="SELECT countIf(partner_predicate)",
                metadata={"query": "partner_predicate", "errors": [], "warnings": [], "notices": []},
            )

        shared = Mock()
        shared.execute.side_effect = run_shared_query
        if fail:
            executors[0].execute.side_effect = ValueError("one bad tile")
        with patch("posthog.hogql.multi_query_execution._CancellableExecutor", return_value=shared):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(run, index) for index in range(2)]
                if fail:
                    with self.assertRaisesRegex(ValueError, "one bad tile"):
                        futures[0].result(timeout=10)
                else:
                    self.assertEqual(futures[0].result(timeout=10).results, [(7,)])
                    self.assertNotIn("partner_predicate", futures[0].result(timeout=10).model_dump_json())
                self.assertEqual(futures[1].result(timeout=10).results, [(7,)])
        self.assertEqual(shared.execute.call_count, 1)
        self.assertEqual(tiles_told_query_started, {0, 1})
        self.assertEqual([executor.execute.call_count for executor in executors], [int(fail), int(fail)])
        decisions = [entry for debug in diagnostics for entry in debug.executions]
        shared_decisions = [entry for entry in decisions if entry["outcome"] != "separate"]
        self.assertEqual(len(shared_decisions), 1)
        self.assertEqual(set(shared_decisions[0]["tile_ids"]), {11, 22})
        self.assertEqual(shared_decisions[0]["outcome"], "fallback" if fail else "shared")
        self.assertEqual(shared_decisions[0]["rule"], "count_fusion")
        self.assertEqual(sum(entry["outcome"] == "separate" for entry in decisions), 2 if fail else 0)
        self.assertNotIn("bad", json.dumps(decisions))

    @parameterized.expand(
        [
            ("every_worker_holds_a_query", 4, 4, 4, False),
            ("finished_job_closes_arrivals", 3, 4, 4, True),
            ("queued_tiles_wait_for_workers", 3, 6, 3, False),
        ]
    )
    def test_plans_over_every_held_query_once_no_partner_can_arrive(
        self, _name: str, counts: int, jobs: int, workers: int, finish_other_job: bool
    ) -> None:
        sharing = DashboardQuerySharing(jobs=jobs, workers=workers, match_window_seconds=30)
        held = Event()
        executors = [
            self.executor(
                f"SELECT count() AS n FROM events WHERE event = 'event_{index}'", held if index == counts - 1 else None
            )
            for index in range(counts)
        ]
        shared = Mock()
        shared.execute.return_value = HogQLQueryResponse(
            results=[tuple(range(counts))],
            columns=[f"__batch_count_{index}" for index in range(counts)],
            types=[(f"__batch_count_{index}", "UInt64") for index in range(counts)],
        )
        with (
            patch("posthog.hogql.multi_query_execution._CancellableExecutor", return_value=shared),
            ThreadPoolExecutor(max_workers=counts) as pool,
        ):
            futures = [pool.submit(sharing.execute, executor) for executor in executors]
            try:
                wait_until(lambda: len(sharing._pending) == counts - 1)
                held.set()
                if finish_other_job:
                    sharing.job_finished()
                results = [future.result(timeout=10).results for future in futures]
            finally:
                held.set()
                sharing.cancel()
        self.assertEqual(sorted(results), [[(index,)] for index in range(counts)])
        self.assertEqual(shared.execute.call_count, 1)
        self.assertEqual([executor.execute.call_count for executor in executors], [0] * counts)

    def test_unsupported_query_does_not_wait_or_retry_its_error(self) -> None:
        executor = self.executor("SELECT * FROM events")
        executor.execute.side_effect = ValueError("bad tile")
        with self.assertRaisesRegex(ValueError, "bad tile"):
            DashboardQuerySharing(jobs=1, workers=1, match_window_seconds=30).execute(executor)
        executor.execute.assert_called_once()

    def test_stream_tile_without_a_query_releases_held_queries(self) -> None:
        executors = [self.executor(f"SELECT count() AS n FROM events WHERE event = 'event_{n}'") for n in range(3)]

        def count(index: int) -> DashboardQuerySharingTileEvent:
            return DashboardQuerySharingTileEvent(
                tile={"id": index, "result": stream._sharing.execute(executors[index]).results}
            )

        def cached() -> DashboardQuerySharingTileEvent:
            return DashboardQuerySharingTileEvent(tile={"id": 3})

        shared = Mock()
        shared.execute.return_value = HogQLQueryResponse(
            results=[(0, 1, 2)], columns=["a", "b", "c"], types=[(column, "UInt64") for column in "abc"]
        )
        with (
            patch("products.dashboards.backend.query_sharing.MATCH_WINDOW_SECONDS", 30),
            patch("posthog.hogql.multi_query_execution._CancellableExecutor", return_value=shared),
            ThreadPoolExecutor(max_workers=1) as reader,
        ):
            stream = DashboardQuerySharingStream(
                jobs=[*(partial(count, index) for index in range(3)), cached], team_id=1, query_id="test"
            )
            chunks = reader.submit(lambda: list(stream.stream()))
            try:
                events = [json.loads(chunk.removeprefix(b"data: ")) for chunk in chunks.result(timeout=10)]
            finally:
                stream._sharing.cancel()
        tiles = {event["tile"]["id"]: event["tile"].get("result") for event in events if event["type"] == "tile"}
        self.assertEqual(tiles, {0: [[0]], 1: [[1]], 2: [[2]], 3: None})
        self.assertEqual(shared.execute.call_count, 1)

    @parameterized.expand([("normal", False), ("debug", True)])
    def test_stream_delivers_fast_tile_before_slow_tile(self, _name: str, debug: bool) -> None:
        release = Event()

        def slow() -> DashboardQuerySharingTileEvent:
            if not release.wait(timeout=10):
                raise AssertionError("Slow tile never released")
            record(rows_read=20, duration_ms=2)
            return DashboardQuerySharingTileEvent(tile={"id": 1})

        def fast() -> DashboardQuerySharingTileEvent:
            record(rows_read=10, duration_ms=1)
            return DashboardQuerySharingTileEvent(tile={"id": 2})

        stream = DashboardQuerySharingStream(
            jobs=[slow, fast], team_id=1, query_id="test", debug_tile_ids=[1, 2] if debug else ()
        )
        iterator = stream.stream()
        try:
            first = json.loads(next(iterator).removeprefix(b"data: "))
            self.assertEqual(first["tile"]["id"], 2)
        finally:
            release.set()
        second = json.loads(next(iterator).removeprefix(b"data: "))
        self.assertEqual(second["tile"]["id"], 1)
        if debug:
            self.assertEqual(first["debug"]["rows_read"], 10)
            self.assertEqual(second["debug"]["rows_read"], 20)
            self.assertEqual(first["debug"]["query_count"] + second["debug"]["query_count"], 2)
            self.assertEqual(first["debug"]["duration_ms"] + second["debug"]["duration_ms"], 3)
        else:
            self.assertNotIn("debug", first)
            self.assertNotIn("debug", second)
        self.assertIn(b'"complete"', next(iterator))
        with self.assertRaises(StopIteration):
            next(iterator)

    @parameterized.expand(
        [
            ("over_capacity_sync", False, False),
            ("over_capacity_async", True, False),
            ("startup_failure_sync", False, True),
            ("startup_failure_async", True, True),
        ]
    )
    def test_stream_that_cannot_start_reports_error_without_running_tiles(
        self, _name: str, asynchronous: bool, startup_fails: bool
    ) -> None:
        job = Mock(return_value=DashboardQuerySharingTileEvent(tile={"id": 1}))
        stream = DashboardQuerySharingStream(jobs=[job], team_id=1, query_id="test")

        async def collect() -> list[bytes]:
            return [chunk async for chunk in stream.astream()]

        slots = BoundedSemaphore(1)
        failing_submit = (
            patch.object(ThreadPoolExecutor, "submit", side_effect=RuntimeError("can't start new thread"))
            if startup_fails
            else nullcontext()
        )
        with patch("products.dashboards.backend.query_sharing_stream._stream_slots", slots), failing_submit:
            if not startup_fails:
                slots.acquire()
            chunks = asyncio.run(collect()) if asynchronous else list(stream.stream())
        self.assertEqual([json.loads(chunk.removeprefix(b"data: ")) for chunk in chunks], [{"type": "error"}])
        job.assert_not_called()
        if startup_fails:
            self.assertTrue(slots.acquire(blocking=False))

    @parameterized.expand(
        [
            ("board_admitted", "board", True),
            ("board_rejected", "board", False),
            ("sharing_admitted", "sharing", True),
            ("sharing_rejected", "sharing", False),
        ]
    )
    def test_counts_admitted_and_rejected_streams(
        self, _name: str, kind: Literal["board", "sharing"], has_slot: bool
    ) -> None:
        labels = {"stream": kind, "outcome": "admitted" if has_slot else "rejected"}

        def count() -> float:
            return REGISTRY.get_sample_value("posthog_dashboard_query_stream_admissions_total", labels) or 0.0

        before = count()
        stream = DashboardQuerySharingStream(
            jobs=[Mock(return_value=DashboardQuerySharingTileEvent(tile={"id": 1}))],
            team_id=1,
            query_id="test",
            kind=kind,
        )
        slots = BoundedSemaphore(1)
        if not has_slot:
            slots.acquire()
        with patch("products.dashboards.backend.query_sharing_stream._stream_slots", slots):
            list(stream.stream())

        self.assertEqual(count() - before, 1)

    @parameterized.expand([("sync", False), ("async", True)])
    def test_disconnect_cancels_queries_and_prevents_late_execution(self, _name: str, asynchronous: bool) -> None:
        release = Event()
        finished = Event()
        executor = self.executor("SELECT * FROM events")

        def slow() -> DashboardQuerySharingTileEvent:
            try:
                if not release.wait(timeout=10):
                    raise AssertionError("Slow tile never released")
                stream._sharing.execute(executor)
                raise AssertionError("Cancelled tile executed")
            except CancelledError:
                return DashboardQuerySharingTileEvent(tile={"id": 1})
            finally:
                finished.set()

        def fast() -> DashboardQuerySharingTileEvent:
            return DashboardQuerySharingTileEvent(tile={"id": 2})

        stream = DashboardQuerySharingStream(jobs=[slow, fast], team_id=1, query_id="test")

        async def disconnect() -> None:
            iterator = stream.astream()
            self.assertIn(b'"id":2', await anext(iterator))
            await iterator.aclose()

        slots = BoundedSemaphore(1)
        try:
            with (
                patch("products.dashboards.backend.query_sharing_stream.cancel_query_on_cluster") as cancel,
                patch("products.dashboards.backend.query_sharing_stream._stream_slots", slots),
            ):
                if asynchronous:
                    asyncio.run(disconnect())
                else:
                    iterator = stream.stream()
                    self.assertIn(b'"id":2', next(iterator))
                    iterator.close()
                self.assertTrue(stream.closed.wait(timeout=10))
                cancel.assert_any_call(team_id=1, client_query_id="test-tile-0-")
                self.assertFalse(slots.acquire(blocking=False))
        finally:
            release.set()
        self.assertTrue(finished.wait(timeout=10))
        self.assertTrue(slots.acquire(timeout=10))
        executor.execute.assert_not_called()

    @parameterized.expand(
        [
            ("duplicate", "1,1"),
            ("invalid", "a"),
            ("negative", "-1"),
            ("oversized", ",".join(str(i) for i in range(1, MAX_CACHED_TILES_BATCH_SIZE + 2))),
        ]
    )
    def test_rejects_invalid_tile_batches(self, _name: str, tile_ids: str) -> None:
        serializer = DashboardQuerySharingParamsSerializer(
            data={"tile_ids": tile_ids, "client_query_id": "00000000-0000-4000-8000-000000000001"}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("tile_ids", serializer.errors)
