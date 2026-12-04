import ast
import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from posthog.integrations.shadow import compare as compare_module
from posthog.integrations.shadow.compare import (
    NOT_FOUND,
    Expected,
    Observed,
    Reason,
    compare_record,
    compare_rows,
    compare_value,
    has_lossy_number,
)
from posthog.integrations.shadow.outcomes import ShadowOutcome

SALT = b"s" * 32
CREATED_AT = datetime(2026, 1, 2, 3, 4, 5, 678_000, tzinfo=UTC)
TOO_BIG = 2**53 + 1


def _expected(**changes: Any) -> Expected:
    row = Expected(
        id=1,
        team_id=10,
        kind="slack",
        external_id="T123",
        errors="",
        created_by_id=7,
        created_at=CREATED_AT,
        auth_type="oauth",
        display_name="Workspace",
        config={"scope": "chat:write", "expires_in": 3600},
        secrets={"access_token": "xoxb-a", "refresh_token": "r-a", "client_secret": "cs-a"},
        row_version=5,
    )
    return dataclasses.replace(row, **changes)


def _observed(**changes: Any) -> Observed:
    row = Observed(
        id=1,
        team_id=10,
        kind="slack",
        external_id="T123",
        errors="",
        created_by_id=7,
        created_at=CREATED_AT,
        auth_type="oauth",
        display_name="Workspace",
        config={"scope": "chat:write", "expires_in": 3600},
        secrets={"access_token": "xoxb-a"},
        source_version=5,
    )
    return dataclasses.replace(row, **changes)


@pytest.mark.parametrize(
    "expected_changes, observed_changes, outcome, reason, fields",
    [
        pytest.param({}, {}, ShadowOutcome.MATCH, Reason.EQUAL, (), id="equal"),
        # Metadata, each field alone.
        pytest.param({}, {"team_id": 11}, ShadowOutcome.MISMATCH, Reason.METADATA, ("team_id",), id="team_id"),
        pytest.param({}, {"kind": "github"}, ShadowOutcome.MISMATCH, Reason.METADATA, ("kind",), id="kind"),
        pytest.param({}, {"auth_type": "token"}, ShadowOutcome.MISMATCH, Reason.METADATA, ("auth_type",), id="auth"),
        pytest.param(
            {}, {"created_by_id": None}, ShadowOutcome.MISMATCH, Reason.METADATA, ("created_by_id",), id="created_by"
        ),
        pytest.param(
            {}, {"display_name": "Other"}, ShadowOutcome.MISMATCH, Reason.METADATA, ("display_name",), id="display"
        ),
        pytest.param(
            {},
            {"created_at": CREATED_AT.replace(microsecond=679_000)},
            ShadowOutcome.MISMATCH,
            Reason.METADATA,
            ("created_at",),
            id="created_at_ms",
        ),
        pytest.param(
            {"created_at": CREATED_AT.replace(microsecond=678_999)},
            {},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="created_at_microseconds_only",
        ),
        pytest.param(
            {},
            {"team_id": 11, "kind": "github"},
            ShadowOutcome.MISMATCH,
            Reason.METADATA,
            ("team_id", "kind"),
            id="two_metadata_fields",
        ),
        # Content, each part alone.
        pytest.param(
            {},
            {"config": {"scope": "chat:read", "expires_in": 3600}},
            ShadowOutcome.MISMATCH,
            Reason.CONTENT,
            ("config.scope",),
            id="config_value",
        ),
        pytest.param(
            {},
            {"config": {"scope": "chat:write"}},
            ShadowOutcome.MISMATCH,
            Reason.CONTENT,
            ("config.expires_in",),
            id="config_key_missing",
        ),
        pytest.param(
            {},
            {"config": {"scope": "chat:write", "expires_in": 3600.0}},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="config_int_and_float_equal",
        ),
        pytest.param(
            {"config": {"flag": True}},
            {"config": {"flag": 1}},
            ShadowOutcome.MISMATCH,
            Reason.CONTENT,
            ("config.flag",),
            id="config_bool_and_int_differ",
        ),
        pytest.param({}, {"errors": "x"}, ShadowOutcome.MISMATCH, Reason.CONTENT, ("errors",), id="errors"),
        pytest.param({}, {"external_id": "T9"}, ShadowOutcome.MISMATCH, Reason.CONTENT, ("external_id",), id="ext"),
        pytest.param(
            {}, {"external_id": None}, ShadowOutcome.MISMATCH, Reason.CONTENT, ("external_id",), id="ext_none"
        ),
        pytest.param(
            {},
            {"secrets": {"access_token": "xoxb-b"}},
            ShadowOutcome.MISMATCH,
            Reason.CONTENT,
            ("secrets.access_token",),
            id="secret_value",
        ),
        # Secret key sets.
        pytest.param(
            {"auth_type": "oauth", "secrets": {"access_token": "a", "refresh_token": "r"}},
            {"auth_type": "oauth", "secrets": {"access_token": "a"}},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="oauth_refresh_token_hidden",
        ),
        pytest.param(
            {"auth_type": "token", "secrets": {"api_key": "a", "refresh_token": "r"}},
            {"auth_type": "token", "secrets": {"api_key": "a"}},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="token_refresh_token_hidden",
        ),
        pytest.param(
            {"auth_type": "credentials", "secrets": {"client_id": "a", "refresh_token": "r"}},
            {"auth_type": "credentials", "secrets": {"client_id": "a"}},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="credentials_refresh_token_hidden",
        ),
        pytest.param(
            {"auth_type": "oauth", "secrets": {"access_token": "a", "client_secret": "c"}},
            {"auth_type": "oauth", "secrets": {"access_token": "a"}},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="oauth_client_secret_hidden",
        ),
        pytest.param(
            {"auth_type": "credentials", "secrets": {"client_id": "a", "client_secret": "c"}},
            {"auth_type": "credentials", "secrets": {"client_id": "a"}},
            ShadowOutcome.MISMATCH,
            Reason.MISSING_SECRET_KEYS,
            ("secrets.client_secret",),
            id="credentials_client_secret_missing",
        ),
        pytest.param(
            {"auth_type": "credentials", "secrets": {"client_id": "a", "client_secret": "c"}},
            {"auth_type": "credentials", "secrets": {"client_id": "a", "client_secret": "c"}},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="credentials_client_secret_exposed",
        ),
        pytest.param(
            {},
            {"secrets": {}},
            ShadowOutcome.MISMATCH,
            Reason.MISSING_SECRET_KEYS,
            ("secrets.access_token",),
            id="exposed_key_missing",
        ),
        pytest.param(
            {},
            {"secrets": {"access_token": "xoxb-a", "webhook_secret": "w"}},
            ShadowOutcome.MISMATCH,
            Reason.EXTRA_SECRET_KEYS,
            ("secrets.webhook_secret",),
            id="extra_secret_key",
        ),
        pytest.param(
            {},
            {"secrets": {"access_token": "xoxb-a", "refresh_token": "r-a"}},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="hidden_key_returned_with_same_value",
        ),
        # Versions.
        pytest.param({}, {"source_version": 4}, ShadowOutcome.SERVICE_BEHIND, Reason.SERVICE_BEHIND, (), id="behind"),
        pytest.param({}, {"source_version": 6}, ShadowOutcome.SERVICE_AHEAD, Reason.SERVICE_AHEAD, (), id="ahead"),
        pytest.param({}, {"source_version": None}, ShadowOutcome.MATCH, Reason.EQUAL, (), id="service_version_null"),
        pytest.param({"row_version": None}, {}, ShadowOutcome.MATCH, Reason.EQUAL, (), id="django_version_null"),
        pytest.param(
            {"row_version": None},
            {"source_version": None},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="both_versions_null",
        ),
        pytest.param(
            {},
            {"source_version": None, "errors": "x"},
            ShadowOutcome.MISMATCH,
            Reason.CONTENT,
            ("errors",),
            id="null_version_still_compares_content",
        ),
        pytest.param(
            {},
            {"source_version": 4, "team_id": 11},
            ShadowOutcome.SERVICE_BEHIND,
            Reason.SERVICE_BEHIND,
            (),
            id="version_before_metadata",
        ),
        # Unreadable secrets.
        pytest.param(
            {"unreadable": True, "secrets": {}},
            {"unreadable": True, "secrets": {}},
            ShadowOutcome.UNREADABLE,
            Reason.BOTH_UNREADABLE,
            (),
            id="both_unreadable",
        ),
        pytest.param(
            {"unreadable": True, "secrets": {}},
            {},
            ShadowOutcome.MISMATCH,
            Reason.UNREADABLE_IN_DJANGO,
            (),
            id="unreadable_in_django",
        ),
        pytest.param(
            {},
            {"unreadable": True, "secrets": {}},
            ShadowOutcome.MISMATCH,
            Reason.UNREADABLE_IN_SERVICE,
            (),
            id="unreadable_in_service",
        ),
        pytest.param(
            {"unreadable": True, "secrets": {}},
            {"unreadable": True, "secrets": {}, "source_version": 4},
            ShadowOutcome.SERVICE_BEHIND,
            Reason.SERVICE_BEHIND,
            (),
            id="version_before_unreadable",
        ),
        pytest.param(
            {"unreadable": True, "secrets": {}},
            {"unreadable": True, "secrets": {}, "team_id": 11},
            ShadowOutcome.UNREADABLE,
            Reason.BOTH_UNREADABLE,
            (),
            id="unreadable_before_metadata",
        ),
        # Numbers that JSON cannot carry exactly.
        pytest.param(
            {"config": {"id": TOO_BIG}},
            {"config": {"id": TOO_BIG - 1}},
            ShadowOutcome.EXCLUDED_LOSSY_NUMBER,
            Reason.LOSSY_NUMBER,
            (),
            id="lossy_config",
        ),
        pytest.param(
            {"secrets": {"access_token": TOO_BIG}},
            {"secrets": {"access_token": TOO_BIG}},
            ShadowOutcome.EXCLUDED_LOSSY_NUMBER,
            Reason.LOSSY_NUMBER,
            (),
            id="lossy_secret",
        ),
        pytest.param(
            {"config": {"nested": [{"id": TOO_BIG}]}},
            {"team_id": 11},
            ShadowOutcome.EXCLUDED_LOSSY_NUMBER,
            Reason.LOSSY_NUMBER,
            (),
            id="lossy_nested_before_metadata",
        ),
        pytest.param(
            {"config": {"id": 2**53}},
            {"config": {"id": TOO_BIG}},
            ShadowOutcome.MISMATCH,
            Reason.LOSSY_NUMBER_IN_SERVICE,
            ("config.id",),
            id="lossy_config_only_in_service",
        ),
        pytest.param(
            {"secrets": {"access_token": 2**53}},
            {"secrets": {"access_token": TOO_BIG}},
            ShadowOutcome.MISMATCH,
            Reason.LOSSY_NUMBER_IN_SERVICE,
            ("secrets.access_token",),
            id="lossy_secret_only_in_service",
        ),
        pytest.param(
            {"config": {"id": 2**53}},
            {"config": {"id": 2**53}},
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            id="two_to_the_53_is_exact",
        ),
    ],
)
def test_compare_record(
    expected_changes: dict[str, Any],
    observed_changes: dict[str, Any],
    outcome: ShadowOutcome,
    reason: Reason,
    fields: tuple[str, ...],
) -> None:
    result = compare_record(_expected(**expected_changes), _observed(**observed_changes), salt=SALT)

    assert (result.outcome, result.reason, result.fields) == (outcome, reason, fields)


@pytest.mark.parametrize(
    "expected, observed, outcome, reason, fields",
    [
        pytest.param(NOT_FOUND, NOT_FOUND, ShadowOutcome.MATCH, Reason.BOTH_NOT_FOUND, (), id="both_not_found"),
        pytest.param(
            _expected(), NOT_FOUND, ShadowOutcome.MISSING_IN_SERVICE, Reason.MISSING_IN_SERVICE, (), id="missing"
        ),
        pytest.param(NOT_FOUND, _observed(), ShadowOutcome.EXTRA_IN_SERVICE, Reason.EXTRA_IN_SERVICE, (), id="extra"),
        pytest.param(_expected(), _observed(id=2), ShadowOutcome.MISMATCH, Reason.OTHER_ROW, ("id",), id="other_row"),
        pytest.param(
            _expected(),
            _observed(id=2, source_version=1),
            ShadowOutcome.MISMATCH,
            Reason.OTHER_ROW,
            ("id",),
            id="presence_before_version",
        ),
    ],
)
def test_compare_record_presence(
    expected: Any, observed: Any, outcome: ShadowOutcome, reason: Reason, fields: tuple[str, ...]
) -> None:
    result = compare_record(expected, observed, salt=SALT)

    assert (result.outcome, result.reason, result.fields) == (outcome, reason, fields)


def test_compare_record_without_salt_uses_a_random_one() -> None:
    assert compare_record(_expected(), _observed()).outcome == ShadowOutcome.MATCH
    assert compare_record(_expected(), _observed(errors="x")).fields == ("errors",)


def _rows(*ids: int, kind: str = "slack") -> tuple[list[Expected], list[Observed]]:
    return [_expected(id=row_id, kind=kind) for row_id in ids], [_observed(id=row_id, kind=kind) for row_id in ids]


@pytest.mark.parametrize(
    "expected_ids, observed_ids, outcome, reason, fields, record_outcomes",
    [
        pytest.param([], [], ShadowOutcome.MATCH, Reason.EQUAL, (), {}, id="both_empty"),
        pytest.param(
            [1, 2, 3],
            [1, 2, 3],
            ShadowOutcome.MATCH,
            Reason.EQUAL,
            (),
            {1: ShadowOutcome.MATCH, 2: ShadowOutcome.MATCH, 3: ShadowOutcome.MATCH},
            id="equal",
        ),
        pytest.param(
            [1, 2, 3],
            [1, 3, 2],
            ShadowOutcome.MISMATCH,
            Reason.ORDER,
            (),
            {1: ShadowOutcome.MATCH, 2: ShadowOutcome.MATCH, 3: ShadowOutcome.MATCH},
            id="order",
        ),
        pytest.param(
            [1, 2, 3],
            [1, 3],
            ShadowOutcome.MISSING_IN_SERVICE,
            Reason.MISSING_IN_SERVICE,
            (),
            {1: ShadowOutcome.MATCH, 2: ShadowOutcome.MISSING_IN_SERVICE, 3: ShadowOutcome.MATCH},
            id="missing_id",
        ),
        pytest.param(
            [1, 3],
            [1, 2, 3],
            ShadowOutcome.EXTRA_IN_SERVICE,
            Reason.EXTRA_IN_SERVICE,
            (),
            {1: ShadowOutcome.MATCH, 3: ShadowOutcome.MATCH, 2: ShadowOutcome.EXTRA_IN_SERVICE},
            id="extra_id",
        ),
        pytest.param(
            [1, 2],
            [1, 3],
            ShadowOutcome.MISSING_IN_SERVICE,
            Reason.MISSING_IN_SERVICE,
            (),
            {1: ShadowOutcome.MATCH, 2: ShadowOutcome.MISSING_IN_SERVICE, 3: ShadowOutcome.EXTRA_IN_SERVICE},
            id="missing_ranks_above_extra",
        ),
        pytest.param(
            [1, 2, 3],
            [3, 1],
            ShadowOutcome.MISMATCH,
            Reason.ORDER,
            (),
            {1: ShadowOutcome.MATCH, 2: ShadowOutcome.MISSING_IN_SERVICE, 3: ShadowOutcome.MATCH},
            id="order_of_shared_ids",
        ),
        pytest.param(
            [1, 2],
            [1, 2, 2],
            ShadowOutcome.MISMATCH,
            Reason.DUPLICATE_IDS,
            ("2",),
            {1: ShadowOutcome.MATCH, 2: ShadowOutcome.MATCH},
            id="duplicate_id",
        ),
    ],
)
def test_compare_rows_id_set_and_order(
    expected_ids: list[int],
    observed_ids: list[int],
    outcome: ShadowOutcome,
    reason: Reason,
    fields: tuple[str, ...],
    record_outcomes: dict[int, ShadowOutcome],
) -> None:
    result = compare_rows(
        [_expected(id=row_id) for row_id in expected_ids], [_observed(id=row_id) for row_id in observed_ids], salt=SALT
    )

    assert (result.outcome, result.reason, result.fields) == (outcome, reason, fields)
    assert {record.id: record.outcome for record in result.records} == record_outcomes


@pytest.mark.parametrize(
    "observed_changes, outcome, reason, fields",
    [
        pytest.param({"errors": "x"}, ShadowOutcome.MISMATCH, Reason.CONTENT, ("errors",), id="mismatch"),
        pytest.param({"source_version": 4}, ShadowOutcome.SERVICE_BEHIND, Reason.SERVICE_BEHIND, (), id="behind"),
        pytest.param({"source_version": 6}, ShadowOutcome.SERVICE_AHEAD, Reason.SERVICE_AHEAD, (), id="ahead"),
    ],
)
def test_compare_rows_takes_the_worst_record(
    observed_changes: dict[str, Any], outcome: ShadowOutcome, reason: Reason, fields: tuple[str, ...]
) -> None:
    expected, observed = _rows(1, 2)
    observed[1] = dataclasses.replace(observed[1], **observed_changes)
    # Row 1 is behind too, so a mismatch on row 2 must outrank it.
    observed[0] = dataclasses.replace(observed[0], source_version=4)

    result = compare_rows(expected, observed, salt=SALT)

    assert (result.outcome, result.reason, result.fields) == (outcome, reason, fields)
    assert [(record.id, record.kind, record.outcome) for record in result.records] == [
        (1, "slack", ShadowOutcome.SERVICE_BEHIND),
        (2, "slack", outcome),
    ]


@pytest.mark.parametrize(
    "enrolled_kinds, outcome, record_ids",
    [
        pytest.param(None, ShadowOutcome.MISMATCH, [1, 2, 3, 4], id="no_filter"),
        pytest.param({"slack"}, ShadowOutcome.MATCH, [1, 3], id="only_enrolled_kinds"),
        pytest.param(frozenset(), ShadowOutcome.MATCH, [], id="no_kind_enrolled"),
        pytest.param({"slack", "github"}, ShadowOutcome.MISMATCH, [1, 2, 3, 4], id="all_kinds_enrolled"),
    ],
)
def test_compare_rows_removes_rows_of_kinds_not_enrolled(
    enrolled_kinds: set[str] | None, outcome: ShadowOutcome, record_ids: list[int]
) -> None:
    expected = [
        _expected(id=1),
        _expected(id=2, kind="github"),
        _expected(id=3),
        _expected(id=4, kind="github"),
    ]
    # The github rows are not mirrored yet, and the service holds one github row with other content.
    observed = [_observed(id=1), _observed(id=3), _observed(id=4, kind="github", errors="x")]

    result = compare_rows(expected, observed, enrolled_kinds=enrolled_kinds, salt=SALT)

    assert result.outcome == outcome
    assert [record.id for record in result.records] == record_ids


@pytest.mark.parametrize(
    "expected, observed, outcome",
    [
        pytest.param(True, True, ShadowOutcome.MATCH, id="exists_equal"),
        pytest.param(False, False, ShadowOutcome.MATCH, id="not_exists_equal"),
        pytest.param(True, False, ShadowOutcome.MISMATCH, id="exists_differs"),
        pytest.param(3, 3, ShadowOutcome.MATCH, id="count_equal"),
        pytest.param(0, 0, ShadowOutcome.MATCH, id="count_zero"),
        pytest.param(3, 4, ShadowOutcome.MISMATCH, id="count_differs"),
        pytest.param(True, 1, ShadowOutcome.MISMATCH, id="bool_and_int"),
    ],
)
def test_compare_value(expected: bool | int, observed: bool | int, outcome: ShadowOutcome) -> None:
    result = compare_value(expected, observed)

    assert result.outcome == outcome
    assert result.reason == (Reason.EQUAL if outcome == ShadowOutcome.MATCH else Reason.VALUE)


@pytest.mark.parametrize(
    "config, secrets, lossy",
    [
        pytest.param({"a": 1}, {"t": "x"}, False, id="plain"),
        pytest.param({"a": 2**53}, {}, False, id="two_to_the_53"),
        pytest.param({"a": TOO_BIG}, {}, True, id="config"),
        pytest.param({}, {"t": -TOO_BIG}, True, id="secret_negative"),
        pytest.param({"a": {"b": [1, TOO_BIG]}}, {}, True, id="nested"),
        pytest.param({"a": 1.5}, {}, False, id="float"),
    ],
)
def test_has_lossy_number(config: dict[str, Any], secrets: dict[str, Any], lossy: bool) -> None:
    assert has_lossy_number(_expected(config=config, secrets=secrets)) is lossy
    assert has_lossy_number(_observed(config=config, secrets=secrets)) is lossy


def test_no_config_or_secret_value_in_any_repr() -> None:
    config = {"config-key": "config-value-zq"}
    secrets = {"secret-key": "secret-value-zq"}
    expected = _expected(config=config, secrets=secrets, auth_type="token")
    observed = _observed(config={"config-key": "other-config-value-zq"}, secrets={"secret-key": "other-secret-zq"})
    observed = dataclasses.replace(observed, auth_type="token")

    results = [
        compare_record(expected, observed, salt=SALT),
        compare_rows([expected], [observed], salt=SALT),
        compare_rows([expected], [dataclasses.replace(observed, secrets={**secrets, "extra": "extra-zq"})]),
    ]
    text = " ".join(repr(item) for item in [expected, observed, *results])

    assert "secrets.secret-key" in text
    assert "config.config-key" in text
    assert "-zq" not in text


def test_compare_module_does_no_io() -> None:
    forbidden = (
        "django",
        "posthog.models",
        "posthog.integrations.backend",
        "requests",
        "httpx",
        "urllib",
        "urllib3",
        "socket",
        "logging",
        "structlog",
        "prometheus_client",
        "posthog.integrations.mirror.metrics",
        "posthog.integrations.mirror.client",
    )
    tree = ast.parse(Path(compare_module.__file__).read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")

    assert imported
    assert [
        name for name in imported if any(name == prefix or name.startswith(f"{prefix}.") for prefix in forbidden)
    ] == []
