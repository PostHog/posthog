import datetime as dt

import pytest

from warehouse_destinations_drop_test_databases import REQUIRED_ENV_VARS, main, objects_to_drop

NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.UTC)
RECENT = NOW - dt.timedelta(minutes=10)
OLD = NOW - dt.timedelta(hours=30)
UUID = "123e4567-e89b-42d3-a456-426614174000"
UUID_HEX = UUID.replace("-", "").upper()
CI_ROLE = "TEST_CI_ROLE"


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

    selected = objects_to_drop(
        [(name, created_on, CI_ROLE)],
        object_type="DATABASE",
        owner_role=CI_ROLE,
        run_id=run_id,
        older_than=older_than,
        now=NOW,
    )

    assert selected == ([name] if dropped else [])


@pytest.mark.parametrize(
    "object_type,name,owner,created_on,dropped",
    [
        pytest.param("USER", f"TEST_BATCH_EXPORTS_123_{UUID_HEX}_USER", CI_ROLE, RECENT, True, id="own-run-user"),
        pytest.param("ROLE", f"TEST_BATCH_EXPORTS_456_{UUID_HEX}_ROLE", CI_ROLE, OLD, True, id="old-role"),
        pytest.param("USER", f"TEST_BATCH_EXPORTS_456_{UUID_HEX}_USER", CI_ROLE, RECENT, False, id="other-run-user"),
        pytest.param("USER", f"TEST_BATCH_EXPORTS_123_{UUID_HEX}_USER", "OTHER_ROLE", OLD, False, id="other-owner"),
        pytest.param("ROLE", f"TEST_BATCH_EXPORTS_123_{UUID_HEX}_ROLE", None, OLD, False, id="missing-owner"),
        pytest.param("ROLE", f"TEST_BATCH_EXPORTS_{UUID_HEX}_ROLE", CI_ROLE, OLD, False, id="local-role"),
        pytest.param("USER", "TEST_BATCH_EXPORTS_123_SHORT_USER", CI_ROLE, OLD, False, id="malformed-user"),
        pytest.param("USER", f"TEST_BATCH_EXPORTS_123_{UUID_HEX}_ROLE", CI_ROLE, OLD, False, id="wrong-suffix"),
        pytest.param("DATABASE", f"test_batch_exports_123_{UUID}", "OTHER_ROLE", OLD, False, id="other-database-owner"),
    ],
)
def test_cleanup_matches_identity_type_and_owner(
    object_type: str, name: str, owner: str | None, created_on: dt.datetime, dropped: bool
) -> None:
    selected = objects_to_drop(
        [(name, created_on, owner)],
        object_type=object_type,
        owner_role=CI_ROLE,
        run_id="123",
        older_than=dt.timedelta(hours=24),
        now=NOW,
    )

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
