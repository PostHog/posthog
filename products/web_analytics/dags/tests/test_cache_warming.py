from posthog.test.base import BaseTest
from unittest.mock import patch

import dagster

from products.web_analytics.backend.warming import warm_pass
from products.web_analytics.backend.warming.warm_pass import WARMING_RELEASE_WINDOW_SECONDS, merge_shard_metadata
from products.web_analytics.dags.cache_warming import (
    WarmQueriesConfig,
    split_warmable_queries,
    warm_query_shards_op,
    web_analytics_cache_warming_job,
    web_analytics_cache_warming_schedule,
)


class TestSplitWarmableQueries(BaseTest):
    def _shape(self, team_id: int, n: int) -> dict:
        return {
            "team_id": team_id,
            "query_json": {"kind": "WebOverviewQuery", "n": n},
            "query_count": 5,
            "representative_query_count": 5,
            "normalized_query_hash": f"h{n}",
        }

    def test_shards_are_team_disjoint_and_lossless(self) -> None:
        # A team split across shards breaks the per-shard (team, cache_key)
        # dedupe and warms duplicates; a dropped or duplicated shape silently
        # under- or over-warms. Both fail here.
        queries = [self._shape(team, n) for n, team in enumerate([1, 2, 3, 9, 10, 17, 2, 9, 1])]

        outputs = split_warmable_queries(WarmQueriesConfig(), queries)

        team_to_shard: dict[int, int] = {}
        seen_hashes = []
        for shard_index, out in enumerate(outputs):
            for q in out["queries"]:
                seen_hashes.append(q["normalized_query_hash"])
                previously = team_to_shard.setdefault(q["team_id"], shard_index)
                self.assertEqual(previously, shard_index)
        self.assertEqual(sorted(seen_hashes), sorted(q["normalized_query_hash"] for q in queries))

    def test_scoping_applies_before_sharding(self) -> None:
        # team_ids/limit moved from the warm op to the split — if they stop
        # applying, a scoped Launchpad launch warms the whole fleet while
        # holding the schedule's slot.
        queries = [self._shape(team, n) for n, team in enumerate([1, 2, 1, 3, 1])]

        outputs = split_warmable_queries(WarmQueriesConfig(mode="backfill", team_ids=[1], limit=2), queries)

        shapes = [q for out in outputs for q in out["queries"]]
        self.assertEqual(len(shapes), 2)
        self.assertTrue(all(q["team_id"] == 1 for q in shapes))
        self.assertTrue(all(out["mode"] == "backfill" for out in outputs))

    def test_unknown_mode_fails_before_fanout(self) -> None:
        with self.assertRaises(ValueError):
            split_warmable_queries(WarmQueriesConfig(mode="bogus"), [])

    def test_merged_metadata_counts_every_shard(self) -> None:
        merged = merge_shard_metadata(
            [
                {"queries_warmed": 3, "queries_failed": 1, "mode": "fresh"},
                {"queries_warmed": 4, "queries_failed": 0, "mode": "fresh"},
            ]
        )

        self.assertEqual(merged, {"queries_warmed": 7, "queries_failed": 1, "mode": "fresh"})

    def test_hourly_schedule_config_reaches_every_shard(self) -> None:
        # The schedule writes its run config as a raw dict, so a renamed op alias or
        # config field fails every hourly launch. Dagster checks the window bound only
        # when the op builds WarmQueriesConfig, so the test builds it too.
        with patch("products.web_analytics.dags.cache_warming.check_for_concurrent_runs", return_value=None):
            request = web_analytics_cache_warming_schedule(dagster.build_schedule_context())
        assert isinstance(request, dagster.RunRequest)
        resolved = dagster.validate_run_config(web_analytics_cache_warming_job, request.run_config)
        config = WarmQueriesConfig(**resolved["ops"]["warm_queries_op"]["config"])

        outputs = split_warmable_queries(config, [self._shape(1, 1), self._shape(2, 2)])

        self.assertEqual({out["release_window_seconds"] for out in outputs}, {WARMING_RELEASE_WINDOW_SECONDS})

    def test_pass_deadline_fails_the_op_without_retries(self) -> None:
        with patch(
            "products.web_analytics.backend.warming.warm_pass.warm_queries",
            side_effect=warm_pass.WarmingPassDeadlineExceeded("past the pass deadline"),
        ):
            with self.assertRaises(dagster.Failure) as raised:
                warm_query_shards_op(dagster.build_op_context(), WarmQueriesConfig(), [self._shape(1, 1)])

        self.assertIs(raised.exception.allow_retries, False)
