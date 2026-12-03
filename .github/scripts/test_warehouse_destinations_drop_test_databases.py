import datetime as dt

import pytest

from warehouse_destinations_drop_test_databases import databases_to_drop

NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.UTC)
RECENT = NOW - dt.timedelta(minutes=10)
OLD = NOW - dt.timedelta(hours=30)


@pytest.mark.parametrize(
    "name,created_on,run_id,older_than_hours,dropped",
    [
        pytest.param("test_batch_exports_123_a1b2", RECENT, "123", None, True, id="own-run"),
        pytest.param("TEST_BATCH_EXPORTS_123_A1B2", RECENT, "123", None, True, id="own-run-upper-case"),
        pytest.param("test_batch_exports_456_a1b2", RECENT, "123", None, False, id="concurrent-run-kept"),
        pytest.param("test_batch_exports_1234_a1b2", RECENT, "123", None, False, id="longer-run-id-kept"),
        pytest.param("test_batch_exports_a1b2-c3d4", RECENT, "123", None, False, id="local-name-kept"),
        pytest.param("test_batch_exports_456_a1b2", OLD, "123", None, False, id="old-without-sweep-kept"),
        pytest.param("test_batch_exports_456_a1b2", OLD, "123", 24, True, id="old-swept"),
        pytest.param("test_batch_exports_a1b2-c3d4", OLD, None, 24, True, id="old-local-name-swept"),
        pytest.param("test_batch_exports_456_a1b2", RECENT, None, 24, False, id="recent-not-swept"),
        pytest.param("analytics", OLD, "123", 24, False, id="other-database-never"),
        pytest.param("test_batch_exportsX123_a1b2", OLD, "123", 24, False, id="like-wildcard-match-never"),
    ],
)
def test_databases_to_drop(
    name: str, created_on: dt.datetime, run_id: str | None, older_than_hours: int | None, dropped: bool
) -> None:
    older_than = dt.timedelta(hours=older_than_hours) if older_than_hours is not None else None

    selected = databases_to_drop([(name, created_on)], run_id=run_id, older_than=older_than, now=NOW)

    assert selected == ([name] if dropped else [])
