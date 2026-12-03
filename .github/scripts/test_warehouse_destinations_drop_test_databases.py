import datetime as dt

import pytest

from warehouse_destinations_drop_test_databases import REQUIRED_ENV_VARS, databases_to_drop, main

NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.UTC)
RECENT = NOW - dt.timedelta(minutes=10)
OLD = NOW - dt.timedelta(hours=30)
UUID = "123e4567-e89b-42d3-a456-426614174000"


@pytest.mark.parametrize(
    "name,created_on,run_id,older_than_hours,dropped",
    [
        pytest.param(f"test_batch_exports_123_{UUID}", RECENT, "123", None, True, id="own-run"),
        pytest.param(f"TEST_BATCH_EXPORTS_123_{UUID.upper()}", RECENT, "123", None, True, id="own-run-upper-case"),
        pytest.param(f"test_batch_exports_456_{UUID}", RECENT, "123", None, False, id="concurrent-run-kept"),
        pytest.param(f"test_batch_exports_1234_{UUID}", RECENT, "123", None, False, id="longer-run-id-kept"),
        pytest.param(f"test_batch_exports_456_{UUID}", OLD, "123", None, False, id="old-without-sweep-kept"),
        pytest.param(f"test_batch_exports_456_{UUID}", OLD, "123", 24, True, id="old-ci-name-swept"),
        pytest.param(f"test_batch_exports_{UUID}", OLD, None, 24, False, id="old-local-name-kept"),
        pytest.param(f"test_batch_exports_456_{UUID}", RECENT, None, 24, False, id="recent-not-swept"),
        pytest.param("test_batch_exports_archive", OLD, "123", 24, False, id="same-prefix-kept"),
        pytest.param("test_batch_exports_123_a1b2", OLD, "123", 24, False, id="incomplete-uuid-kept"),
        pytest.param(f"test_batch_exports_123_{UUID}_archive", OLD, "123", 24, False, id="extra-suffix-kept"),
        pytest.param("analytics", OLD, "123", 24, False, id="other-database-never"),
        pytest.param(f"test_batch_exportsX123_{UUID}", OLD, "123", 24, False, id="like-wildcard-match-never"),
    ],
)
def test_databases_to_drop(
    name: str, created_on: dt.datetime, run_id: str | None, older_than_hours: int | None, dropped: bool
) -> None:
    older_than = dt.timedelta(hours=older_than_hours) if older_than_hours is not None else None

    selected = databases_to_drop([(name, created_on)], run_id=run_id, older_than=older_than, now=NOW)

    assert selected == ([name] if dropped else [])


@pytest.mark.parametrize("role", [None, ""], ids=["unset", "empty"])
def test_cleanup_requires_explicit_role(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], role: str | None
) -> None:
    for name in REQUIRED_ENV_VARS:
        monkeypatch.setenv(name, "test-value")
    if role is None:
        monkeypatch.delenv("SNOWFLAKE_ROLE", raising=False)
    else:
        monkeypatch.setenv("SNOWFLAKE_ROLE", role)

    assert main(["--run-id", "123"]) == 1
    assert "variables are not set: SNOWFLAKE_ROLE" in capsys.readouterr().out
