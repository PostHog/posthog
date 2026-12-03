import datetime as dt

from posthog.test.base import APIBaseTest, ClickhouseTestMixin

from parameterized import parameterized

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.table_engines import AggregatingMergeTree, MergeTreeEngine, ReplicationScheme
from posthog.clickhouse.traces.spans import TRACE_ATTRIBUTES_DISTRIBUTED_TABLE_SQL
from posthog.clickhouse.traces.trace_attributes import TABLE_NAME, _trace_attributes_table_sql

DATE_FROM = "2026-06-02T07:00:00Z"
DATE_TO = "2026-06-02T09:00:00Z"

# split.key holds 30 spans across three insert blocks (9 + 10 + 11), and single.key holds 25 in one block.
# Ranked by total count, split.key comes first. Ranked by any single row, single.key would.
# VALUES_KEY repeats the same split for two of its values.
SPLIT_KEY = "split.key"
SINGLE_KEY = "single.key"
VALUES_KEY = "values.key"


def _table_sql(engine_cls: type[MergeTreeEngine]) -> str:
    return _trace_attributes_table_sql(
        TABLE_NAME, str(engine_cls(TABLE_NAME, replication_scheme=ReplicationScheme.REPLICATED))
    )


class TestTracingAttributeStorageParity(ClickhouseTestMixin, APIBaseTest):
    """The attribute endpoints must rank keys and values by their total count, however the storage splits it.

    `trace_attributes` is a plain MergeTree, so every insert block keeps its own row per key. Its
    replacement, `trace_attributes2`, is an AggregatingMergeTree that sums rows when parts merge, but
    unmerged parts still hold split rows. A reader that relies on rows being merged (for example one
    that drops `sum()` because the table "is already aggregated") would rank keys wrongly on both
    engines. These cases pin that both engines, merged or not, give the same answer.
    """

    def _setup_table(self, engine_cls: type[MergeTreeEngine], merge: bool) -> None:
        sync_execute("DROP TABLE IF EXISTS trace_attributes_distributed")
        sync_execute("DROP TABLE IF EXISTS trace_attributes")
        sync_execute(_table_sql(engine_cls))
        sync_execute(TRACE_ATTRIBUTES_DISTRIBUTED_TABLE_SQL())
        if not merge:
            # A background merge would collapse the split rows on the aggregating engine.
            sync_execute("SYSTEM STOP MERGES trace_attributes")

        bucket = dt.datetime(2026, 6, 2, 8, 0, 0).strftime("%Y-%m-%d %H:%M:%S")
        # A future expiry keeps TTL from emptying the fixture mid-run.
        expiry = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")

        def insert(key: str, value: str, count: int) -> None:
            sync_execute(
                "INSERT INTO trace_attributes (team_id, time_bucket, original_expiry_time_bucket, service_name, "
                "resource_fingerprint, attribute_key, attribute_value, attribute_count, attribute_type) VALUES "
                f"({self.team.id}, '{bucket}', '{expiry}', 'svc', 0, '{key}', '{value}', {count}, 'span_attribute')"
            )

        # Separate INSERT statements create separate parts, so the rows stay split until a merge. The counts
        # differ because a replicated table drops an INSERT block identical to an earlier one.
        for count in (9, 10, 11):
            insert(SPLIT_KEY, "v", count)
            insert(VALUES_KEY, "split-value", count)
        insert(SINGLE_KEY, "v", 25)
        insert(VALUES_KEY, "single-value", 25)
        if merge:
            sync_execute("OPTIMIZE TABLE trace_attributes FINAL")

    def tearDown(self):
        sync_execute("DROP TABLE IF EXISTS trace_attributes_distributed")
        sync_execute("DROP TABLE IF EXISTS trace_attributes")
        super().tearDown()

    def _get(self, path: str, params: dict) -> list[dict]:
        query_params = {"dateRange": f'{{"date_from": "{DATE_FROM}", "date_to": "{DATE_TO}"}}', **params}
        res = self.client.get(f"/api/projects/{self.team.id}/tracing/spans/{path}", query_params)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()["results"]

    @parameterized.expand(
        [
            ("merge_tree_unmerged", MergeTreeEngine, False),
            ("aggregating_unmerged", AggregatingMergeTree, False),
            ("aggregating_merged", AggregatingMergeTree, True),
        ]
    )
    def test_ranks_by_total_count(self, _name, engine_cls, merge):
        self._setup_table(engine_cls, merge)

        names = [r["name"] for r in self._get("attributes", {"attribute_type": "span_attribute"})]
        self.assertLess(names.index(SPLIT_KEY), names.index(SINGLE_KEY), names)

        values = [r["name"] for r in self._get("values", {"key": VALUES_KEY, "attribute_type": "span_attribute"})]
        self.assertEqual(values, ["split-value", "single-value"])
