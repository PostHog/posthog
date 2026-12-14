# ClickHouse deletion coverage

See the [deletion target registry](../../posthog/models/deletion_targets.py) for the operations each table supports.
When adding a table, run the [coverage tests](../../posthog/clickhouse/test/test_deletion_coverage.py) to check its registration.
