import gzip
import json
import logging
from datetime import datetime, timedelta

from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_log_archive import SHARDED_QUERY_LOG_ARCHIVE_V3_TABLE
from posthog.models import Team
from posthog.models.instance_setting import override_instance_config

from products.web_analytics.backend.models.web_analytics_filter_preset import WebAnalyticsFilterPreset
from products.web_analytics.backend.warming import warm_pass
from products.web_analytics.backend.warming.demand_selection import (
    PRESET_LANE_MAX_PRESETS_PER_TEAM,
    PRESET_LANE_MAX_SHAPES_PER_PRESET,
    queries_to_keep_fresh,
    select_warmable_queries,
)

LOG = logging.getLogger(__name__)


class TestFleetQuerySelection(BaseTest):
    @patch("products.web_analytics.backend.warming.demand_selection.sync_execute")
    def test_parses_fleet_rows_into_query_infos(self, mock_exec: MagicMock) -> None:
        # Guards the row-shape contract with the selection SQL: the summed and
        # representative counts are distinct columns (the raw guard keys on the
        # representative, so they must not be swapped), and observed_date_froms is
        # carried through untouched for build_replay_runner to deepen later — the
        # selection output keeps each shape's faithful representative range. A
        # column reorder or dropped column fails here.
        mock_exec.return_value = [
            (101, '{"kind": "WebOverviewQuery", "dateRange": {"date_from": "-7d"}}', 50, 8, "hash-a", ["-7d", "-90d"]),
            (202, '{"kind": "WebStatsTableQuery"}', 12, 12, "hash-b", ["mStart"]),
        ]
        result = queries_to_keep_fresh(LOG, days=7, minimum_query_count=10, max_shapes=100)

        self.assertEqual(
            result,
            [
                {
                    "team_id": 101,
                    "query_json": {"kind": "WebOverviewQuery", "dateRange": {"date_from": "-7d"}},
                    "query_count": 50,
                    "representative_query_count": 8,
                    "normalized_query_hash": "hash-a",
                    "observed_date_froms": ["-7d", "-90d"],
                },
                {
                    "team_id": 202,
                    "query_json": {"kind": "WebStatsTableQuery"},
                    "query_count": 12,
                    "representative_query_count": 12,
                    "normalized_query_hash": "hash-b",
                    "observed_date_froms": ["mStart"],
                },
            ],
        )

    @parameterized.expand(
        [
            # The archive path drops preset ids, so only the preset lane may still pay
            # for the system.query_log scan.
            ("archive", False, "FROM query_log_archive", "system.query_log"),
            ("preset_lane_query_log", True, "system.query_log", "query_log_archive"),
        ]
    )
    @patch(
        "products.web_analytics.backend.warming.demand_selection._apply_preset_lane",
        side_effect=lambda _c, rows, _m, _e: rows,
    )
    @patch("products.web_analytics.backend.warming.demand_selection.sync_execute", return_value=[])
    def test_selection_reads_the_source_its_lane_needs(
        self,
        _name: str,
        preset_lane: bool,
        expected_source: str,
        unexpected_source: str,
        mock_exec: MagicMock,
        _mock_lane: MagicMock,
    ) -> None:
        # clickhouse_driver %-formats the query when params are passed, so literal
        # % (the LIKE prefilter) must be written as %%. A bare % would crash only
        # in production, because tests mock sync_execute away.
        queries_to_keep_fresh(LOG, days=2, minimum_query_count=10, max_shapes=100, preset_lane=preset_lane)

        sql, params = mock_exec.call_args[0]
        rendered = sql % dict.fromkeys(params, "1")  # what the driver's substitution does

        self.assertIn(expected_source, rendered)
        self.assertNotIn(unexpected_source, rendered)
        if preset_lane:
            self.assertIn("""LIKE '%"kind":"Web%'""", rendered)

    @patch("products.web_analytics.backend.warming.demand_selection._read_cached_warmable_queries", return_value=None)
    @patch("products.web_analytics.backend.warming.demand_selection._write_cached_warmable_queries")
    @patch("products.web_analytics.backend.warming.demand_selection.sync_execute", return_value=[])
    def test_op_reads_instance_settings(
        self, _mock_exec: MagicMock, _mock_write: MagicMock, _mock_read: MagicMock
    ) -> None:
        # Runs the op against the real instance-setting machinery so a renamed or
        # unregistered setting key fails here instead of at the hourly run. Cache
        # forced to miss so the assertion doesn't depend on Redis state.
        result = select_warmable_queries(LOG).queries
        self.assertEqual(result, [])

    @patch(
        "products.web_analytics.backend.warming.demand_selection.get_sticky_warm_shapes",
        return_value=[
            {
                "team_id": 42,
                "recorded_at": 0,
                "query": {"kind": "WebOverviewQuery", "dateRange": {"date_from": "-7d"}, "properties": []},
            }
        ],
    )
    @patch("products.web_analytics.backend.warming.demand_selection._read_cached_warmable_queries", return_value=[])
    def test_op_unions_sticky_shapes_into_selection(self, _mock_read: MagicMock, _mock_sticky: MagicMock) -> None:
        # A check-missed shape recorded between selection rotations must reach the
        # warm pass without waiting out the selection cache's TTL, and it must
        # carry the full query_info contract (the warm pass indexes these keys).
        result = select_warmable_queries(LOG).queries

        self.assertEqual(len(result), 1)
        entry = result[0]
        self.assertEqual(entry["team_id"], 42)
        self.assertEqual(entry["query_json"]["kind"], "WebOverviewQuery")
        self.assertEqual(entry["observed_date_froms"], ["-7d"])
        # Below the raw-replay demand bar, so a shape whose eligibility changed
        # can never be amplified into raw background scans.
        self.assertLess(entry["representative_query_count"], warm_pass.RAW_REPLAY_MIN_QUERY_COUNT)
        self.assertIsInstance(entry["normalized_query_hash"], int)


class TestFleetQuerySelectionFromArchive(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_execute(f"TRUNCATE TABLE {SHARDED_QUERY_LOG_ARCHIVE_V3_TABLE}")

    def _insert_chain(
        self,
        chain_id: str,
        query: dict,
        lc_kind: str = "request",
        lc_id: str = "",
        status: str = "QueryFinish",
        query_type: str = "web_overview_query",
    ) -> None:
        sync_execute(
            f"""
            INSERT INTO {SHARDED_QUERY_LOG_ARCHIVE_V3_TABLE}
                (initial_query_start_time, team_id, initial_query_id, is_initial_query, type,
                 query_kind_by_root, lc_kind, lc_id, lc_feature, lc_query_type, lc_query__kind, lc_query)
            VALUES (now64(6), %(team_id)s, %(chain_id)s, 1, %(status)s,
                    (1, 'Select'), %(lc_kind)s, %(lc_id)s, 'query', %(query_type)s, %(kind)s, %(lc_query)s)
            """,
            {
                "team_id": self.team.pk,
                "chain_id": chain_id,
                "status": status,
                "lc_kind": lc_kind,
                "lc_id": lc_id,
                "query_type": query_type,
                "kind": query["kind"],
                "lc_query": json.dumps(query),
            },
        )

    # The archive has no trigger tag, so background replays are told apart from user
    # reads by kind and celery task id. Any of them leaking in keeps a shape hot forever.
    @parameterized.expand(
        [
            ("dagster_warmer_without_kind", "", ""),
            (
                "stale_revalidation_task",
                "celery",
                "products.web_analytics.backend.tasks.lazy_precompute_revalidation.revalidate_web_analytics_precompute",
            ),
            ("insight_cache_warmer_task", "celery", "posthog.caching.warming.warm_insight_cache_task"),
            ("temporal_workflow", "temporal", ""),
        ]
    )
    def test_counts_user_reads_and_ignores_background_replays(
        self, _name: str, background_kind: str, background_task_id: str
    ) -> None:
        user_shape = {"kind": "WebOverviewQuery", "dateRange": {"date_from": "-7d"}, "properties": []}
        background_shape = {"kind": "WebStatsTableQuery", "breakdownBy": "Page", "dateRange": {"date_from": "-7d"}}
        self._insert_chain("user-sync", user_shape)
        # A dashboard tile computed asynchronously on a user's behalf lands in the archive as
        # celery with the async query task's id. Without it the shape misses the demand floor.
        self._insert_chain(
            "user-async",
            {**user_shape, "dateRange": {"date_from": "-30d"}},
            lc_kind="celery",
            lc_id="posthog.tasks.tasks.process_query_task",
        )
        self._insert_chain("failed", user_shape, status="ExceptionWhileProcessing")
        self._insert_chain("bucket-build", user_shape, query_type="web_overview_lazy_insert")
        for index in range(2):
            self._insert_chain(
                f"background-{index}", background_shape, lc_kind=background_kind, lc_id=background_task_id
            )

        result = queries_to_keep_fresh(LOG, days=1, minimum_query_count=2, max_shapes=100)

        rows = [row for row in result if row["team_id"] == self.team.pk]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["query_json"]["kind"], "WebOverviewQuery")
        self.assertEqual(rows[0]["query_count"], 2)
        self.assertEqual(sorted(rows[0]["observed_date_froms"]), ["-30d", "-7d"])

    @parameterized.expand([("inside_rollout", 1, 1), ("outside_rollout", 0, 0)])
    def test_predictive_rollout_teams_select_shapes_below_the_demand_floor(
        self, _name: str, percent_above_bucket: int, expected_rows: int
    ) -> None:
        self._insert_chain("single-read", {"kind": "WebOverviewQuery", "dateRange": {"date_from": "-7d"}})

        result = queries_to_keep_fresh(
            LOG,
            days=1,
            minimum_query_count=2,
            max_shapes=100,
            rollout_percent=self.team.pk % 100 + percent_above_bucket,
        )

        self.assertEqual(len([row for row in result if row["team_id"] == self.team.pk]), expected_rows)


class TestPresetLane(BaseTest):
    """The preset lane selects shapes a team ran under a saved filter preset, below the
    demand floor. Everything here guards the two things that keeps honest: only real
    presets count, and the lane stays bounded."""

    LAST_SEEN = datetime(2026, 8, 19, 12, 0, 0)

    def _preset(self, short_id: str, team: Team | None = None, deleted: bool = False) -> WebAnalyticsFilterPreset:
        return WebAnalyticsFilterPreset.objects.create(
            team=team or self.team, short_id=short_id, name=short_id, deleted=deleted
        )

    def _row(
        self,
        preset_ids: list[str],
        query_count: int = 1,
        team_id: int | None = None,
        shape: str = "s",
        last_seen: datetime | None = None,
        representative_tagged: bool = True,
    ) -> tuple:
        return (
            team_id or self.team.pk,
            json.dumps({"kind": "WebOverviewQuery", "properties": [{"key": shape}]}),
            query_count,
            query_count,
            f"hash-{shape}",
            ["-7d"],
            preset_ids,
            last_seen or self.LAST_SEEN,
            representative_tagged,
        )

    def _select(self, rows: list[tuple], minimum_query_count: int = 5, rollout_percent: int = 0) -> list[dict]:
        with patch("products.web_analytics.backend.warming.demand_selection.sync_execute", return_value=rows):
            return queries_to_keep_fresh(
                LOG,
                days=7,
                minimum_query_count=minimum_query_count,
                max_shapes=1000,
                preset_lane=True,
                rollout_percent=rollout_percent,
            )

    def test_preset_sql_bounds_ids_and_caps_priority(self) -> None:
        # The id merge across ignored-field variants must stay bounded (an unbounded
        # arrayDistinct(arrayFlatten(...)) let one shape carry an attacker-sized id array
        # into validation), and preset priority must stop at the lane's per-team budget so
        # unvalidated tagged rows can't evict a team's real hot shapes from the selection.
        with patch(
            "products.web_analytics.backend.warming.demand_selection.sync_execute", return_value=[]
        ) as mock_exec:
            queries_to_keep_fresh(
                LOG,
                days=7,
                minimum_query_count=5,
                max_shapes=1000,
                preset_lane=True,
            )
        sql = mock_exec.call_args[0][0]
        self.assertIn("groupUniqArrayArray", sql)
        self.assertNotIn("arrayFlatten", sql)
        self.assertIn("preset_priority DESC", sql)
        self.assertIn("row_number() OVER", sql)

    def test_preset_shape_survives_below_the_demand_floor(self) -> None:
        # The reason the lane exists: exploration rarely runs often enough to clear the
        # floor, so without this a saved preset stays permanently cold.
        self._preset("abc123")

        result = self._select([self._row(["abc123"], query_count=1, shape="tagged"), self._row([], query_count=1)])

        self.assertEqual([row["query_json"]["properties"][0]["key"] for row in result], ["tagged"])
        self.assertEqual(result[0]["preset_ids"], ["abc123"])

    @parameterized.expand([("inside_rollout", 100, ["untagged"]), ("outside_rollout", 0, [])])
    def test_predictive_rollout_teams_keep_untagged_shapes_below_the_demand_floor(
        self, _name: str, rollout_percent: int, expected_shapes: list[str]
    ) -> None:
        result = self._select(
            [self._row([], query_count=1, shape="untagged")],
            rollout_percent=rollout_percent,
        )

        self.assertEqual([row["query_json"]["properties"][0]["key"] for row in result], expected_shapes)

    @parameterized.expand(
        [
            ("deleted", "deleted"),
            ("other_team", "other_team"),
            ("never_existed", "never_existed"),
        ]
    )
    def test_unusable_preset_id_falls_back_to_the_demand_floor(self, _name: str, kind: str) -> None:
        # The preset id reaches us from the client's query tags, so a shape may only skip
        # the demand floor once Postgres agrees the preset is real, live, and this team's.
        if kind == "deleted":
            self._preset("abc123", deleted=True)
        elif kind == "other_team":
            self._preset("abc123", team=Team.objects.create(organization=self.organization))

        below_floor = self._select([self._row(["abc123"], query_count=1)])
        self.assertEqual(below_floor, [])

        # Same shape, now with real demand: it comes back as a plain demand-lane shape,
        # so the id was ignored rather than the row blacklisted.
        above_floor = self._select([self._row(["abc123"], query_count=50)])
        self.assertEqual([row["preset_ids"] for row in above_floor], [[]])

    def test_teams_keep_their_most_recently_used_presets(self) -> None:
        # A team with more presets than the cap keeps the ones it actually opens. Recency
        # comes from the scan, not the model's last_modified_at, which only tracks edits.
        over_cap = PRESET_LANE_MAX_PRESETS_PER_TEAM + 1
        for index in range(over_cap):
            self._preset(f"preset{index}")
        rows = [
            self._row(
                [f"preset{index}"],
                query_count=1,
                shape=f"s{index}",
                # preset0 is the stalest, so it is the one that must drop.
                last_seen=self.LAST_SEEN - timedelta(days=over_cap - index),
            )
            for index in range(over_cap)
        ]

        result = self._select(rows)

        kept = {pid for row in result for pid in row["preset_ids"]}
        self.assertEqual(len(kept), PRESET_LANE_MAX_PRESETS_PER_TEAM)
        self.assertNotIn("preset0", kept)

    def test_one_preset_cannot_mint_unbounded_shapes(self) -> None:
        # Without this a single preset left open across every tab and breakdown would
        # claim hourly background compute for hundreds of shapes.
        self._preset("abc123")
        over_cap = PRESET_LANE_MAX_SHAPES_PER_PRESET + 15
        rows = [self._row(["abc123"], query_count=1, shape=f"s{index}") for index in range(over_cap)]

        result = self._select(rows)

        self.assertEqual(len(result), PRESET_LANE_MAX_SHAPES_PER_PRESET)

    def test_lane_off_leaves_the_selection_alone(self) -> None:
        # With the lane off the selection must be exactly what it was before it existed —
        # no preset columns read, no shape kept below the floor.
        rows = [
            (self.team.pk, '{"kind": "WebOverviewQuery"}', 1, 1, "hash-a", ["-7d"]),
            (self.team.pk, '{"kind": "WebGoalsQuery"}', 50, 50, "hash-b", ["-7d"]),
        ]
        with patch(
            "products.web_analytics.backend.warming.demand_selection.sync_execute", return_value=rows
        ) as mock_exec:
            result = queries_to_keep_fresh(LOG, days=7, minimum_query_count=5, max_shapes=1000, preset_lane=False)

        # No Python-side floor is applied when the lane is off — the SQL's HAVING does it.
        self.assertEqual(len(result), 2)
        self.assertNotIn("preset_ids", result[0])
        self.assertNotIn("notEmpty(preset_ids)", mock_exec.call_args[0][0])


class _FakeObjectStorage:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    def read_bytes(self, key: str, bucket: str | None = None, *, missing_ok: bool = False) -> bytes | None:
        return self.store.get(key)

    def write(self, key: str, content: bytes, extras: dict | None = None, bucket: str | None = None) -> None:
        self.store[key] = content


class TestWarmableQueriesCaching(BaseTest):
    @patch("products.web_analytics.backend.warming.demand_selection.object_storage", new_callable=_FakeObjectStorage)
    @patch("products.web_analytics.backend.warming.demand_selection.sync_execute")
    def test_second_run_reuses_cached_selection(self, mock_exec: MagicMock, _storage: _FakeObjectStorage) -> None:
        # The whole reason this cache exists: the fleet-wide query_log scan is
        # terabytes. If the cache read regresses, the scan runs every warming run
        # again — this fails when the second run re-hits ClickHouse.
        mock_exec.return_value = [(101, '{"kind": "WebOverviewQuery"}', 50, 50, 123, ["-7d"])]

        first = select_warmable_queries(LOG).queries
        second = select_warmable_queries(LOG).queries

        self.assertEqual(mock_exec.call_count, 1)
        self.assertEqual(first, second)
        self.assertEqual(first[0]["team_id"], 101)

    @patch("products.web_analytics.backend.warming.demand_selection.object_storage", new_callable=_FakeObjectStorage)
    @patch("products.web_analytics.backend.warming.demand_selection.sync_execute")
    def test_toggling_the_preset_lane_misses_the_cache(
        self, mock_exec: MagicMock, _storage: _FakeObjectStorage
    ) -> None:
        # The selection is cached for hours, so unless the preset lane flag is part of the
        # cache key, turning it off keeps serving preset shapes until the TTL expires and
        # the kill switch is cosmetic exactly when it is needed.
        mock_exec.return_value = [(101, '{"kind": "WebOverviewQuery"}', 50, 50, 123, ["-7d"], [], None, False)]

        with override_instance_config("WEB_ANALYTICS_WARMING_PRESET_LANE_ENABLED", True):
            select_warmable_queries(LOG)
        with override_instance_config("WEB_ANALYTICS_WARMING_PRESET_LANE_ENABLED", False):
            select_warmable_queries(LOG)

        self.assertEqual(mock_exec.call_count, 2)

    @patch("products.web_analytics.backend.warming.demand_selection.object_storage", new_callable=_FakeObjectStorage)
    @patch("products.web_analytics.backend.warming.demand_selection.sync_execute")
    def test_selection_without_a_rollout_percent_misses_the_cache(
        self, mock_exec: MagicMock, storage: _FakeObjectStorage
    ) -> None:
        mock_exec.return_value = [(101, '{"kind": "WebOverviewQuery"}', 50, 50, 123, ["-7d"])]
        select_warmable_queries(LOG)
        ((key, blob),) = storage.store.items()
        legacy_payload = json.loads(gzip.decompress(blob))
        del legacy_payload["predictive_rollout_percent"]
        legacy_payload["experiment_team_ids"] = [101]
        storage.store[key] = gzip.compress(json.dumps(legacy_payload).encode())

        select_warmable_queries(LOG)

        self.assertEqual(mock_exec.call_count, 2)

    @patch("products.web_analytics.backend.warming.demand_selection.object_storage")
    @patch("products.web_analytics.backend.warming.demand_selection.sync_execute")
    def test_storage_failure_falls_back_to_scan(self, mock_exec: MagicMock, mock_storage: MagicMock) -> None:
        # Object storage being unavailable must degrade to a fresh scan, not break warming.
        mock_storage.read_bytes.side_effect = Exception("storage unavailable")
        mock_exec.return_value = [(101, '{"kind": "WebOverviewQuery"}', 50, 50, 123, ["-7d"])]

        result = select_warmable_queries(LOG).queries

        self.assertEqual(len(result), 1)
        self.assertEqual(mock_exec.call_count, 1)

    @patch("products.web_analytics.backend.warming.demand_selection.object_storage")
    @patch("products.web_analytics.backend.warming.demand_selection.sync_execute")
    def test_malformed_cache_payload_falls_back_to_scan(self, mock_exec: MagicMock, mock_storage: MagicMock) -> None:
        # A decodable-but-malformed blob (missing the expected fields) must miss
        # and trigger a fresh scan, not raise out of the op and skip warming.
        mock_storage.read_bytes.return_value = gzip.compress(json.dumps({"unexpected": "shape"}).encode())
        mock_exec.return_value = [(101, '{"kind": "WebOverviewQuery"}', 50, 50, 123, ["-7d"])]

        result = select_warmable_queries(LOG).queries

        self.assertEqual(len(result), 1)
        self.assertEqual(mock_exec.call_count, 1)
