import time

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

from posthog.hogql.direct_sql.trino_adapter import (
    DIRECT_TRINO_TIMEOUT_ERROR,
    TrinoAdapter,
    bounded_trino_cursor,
    ensure_read_only_raw_trino_query,
    ensure_read_only_raw_trino_statement,
)
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.query_stats import query_stats_scope

from products.managed_warehouse.backend.facade.contracts import ManagedWarehouseTarget

_MIXINS_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins"


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO events VALUES (1)",
        "DELETE FROM events",
        "CALL system.runtime.kill_query()",
        "SELECT 1; SELECT 2",
    ],
)
def test_raw_trino_queries_reject_non_read_only_sql(sql: str) -> None:
    with pytest.raises(ExposedHogQLError):
        ensure_read_only_raw_trino_statement(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "WITH SESSION query_max_scan_physical_bytes='1TB', query_max_run_time='10m' SELECT * FROM some_table",
        "with session query_max_run_time = '10m' select 1",
        "With Session query_max_run_time='10m' SELECT 1",
        "-- note\nWITH SESSION query_max_run_time='10m' SELECT 1",
        "/* note */ WITH SESSION query_max_run_time='10m' SELECT 1",
        "/* a */ -- b\n  WITH /* c */ SESSION query_max_run_time='10m' SELECT 1",
        "WITH\n  SESSION\n  query_max_run_time='10m' SELECT 1",
        "WITH SESSION some_catalog.some_property=true SELECT 1",
        "SET SESSION query_max_scan_physical_bytes='1TB'",
        "USE some_catalog.some_schema",
    ],
)
def test_raw_trino_queries_reject_session_overrides(sql: str) -> None:
    with pytest.raises(ExposedHogQLError):
        ensure_read_only_raw_trino_statement(sql)


def test_raw_trino_session_override_error_names_the_clause() -> None:
    with pytest.raises(ExposedHogQLError, match="WITH SESSION"):
        ensure_read_only_raw_trino_statement("WITH SESSION query_max_run_time='10m' SELECT 1")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM events",
        "WITH recent AS (SELECT 1) SELECT * FROM recent",
        "WITH SESSION (a) AS (SELECT 1) SELECT a FROM session",
        "SELECT session FROM events",
        "SELECT 'WITH SESSION x = 1'",
        "SELECT 1 -- WITH SESSION x = 1",
    ],
)
def test_raw_trino_queries_accept_single_select(sql: str) -> None:
    assert ensure_read_only_raw_trino_statement(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM events",
        "SHOW CATALOGS",
        "show catalogs like 'post%'",
        "SHOW SCHEMAS",
        """SHOW SCHEMAS FROM "posthog" LIKE 'team$_%' ESCAPE '$'""",
        "SHOW TABLES IN posthog.team_1",
        "SHOW COLUMNS FROM posthog.team_1.events",
        "SHOW FUNCTIONS LIKE 'array%'",
        'DESCRIBE posthog."team_1".events',
        "DESC events;",
        "-- plan\nEXPLAIN SELECT * FROM events",
        "EXPLAIN ANALYZE VERBOSE SELECT 1",
        "EXPLAIN (TYPE IO, FORMAT JSON) WITH recent AS (SELECT 1) SELECT * FROM recent",
    ],
)
def test_raw_trino_query_guard_accepts_selects_and_catalog_listings(sql: str) -> None:
    assert ensure_read_only_raw_trino_query(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO events VALUES (1)",
        "SHOW CATALOGS; DROP TABLE events",
        "SHOW SESSION",
        "SHOW CREATE TABLE events",
        "SHOW GRANTS",
        "SHOW STATS FOR (SELECT 1)",
        "SHOW TABLES FROM posthog WHERE 1 = 1",
        "SHOW COLUMNS",
        "DESCRIBE OUTPUT prepared",
        "DESCRIBE events UNION SELECT 1",
        "EXPLAIN",
        "EXPLAIN INSERT INTO events SELECT 1",
        "EXPLAIN ANALYZE DELETE FROM events",
        "EXPLAIN EXPLAIN SELECT 1",
        "EXPLAIN SHOW CATALOGS",
        "EXPLAIN (TYPE IO) CREATE TABLE copy AS SELECT 1",
        "EXPLAIN (SELECT 1) INSERT INTO events SELECT 1",
        "EXPLAIN WITH SESSION query_max_run_time='10m' SELECT 1",
        "EXPLAIN ANALYZE CALL system.runtime.kill_query()",
        "SET SESSION query_max_run_time='10m'",
        "USE some_catalog.some_schema",
        "PREPARE listing FROM SHOW CATALOGS",
        "EXECUTE listing",
    ],
)
def test_raw_trino_query_guard_rejects_writes_and_session_changes(sql: str) -> None:
    with pytest.raises(ExposedHogQLError):
        ensure_read_only_raw_trino_query(sql)


@pytest.mark.parametrize(
    ("request_sql", "request_values", "expected_execute_args"),
    [
        ("SELECT id, active FROM users", None, ("SELECT id, active FROM users",)),
        (
            "SELECT id, active FROM users -- %(unbound)s",
            None,
            ("SELECT id, active FROM users -- %(unbound)s",),
        ),
        (
            "SELECT id, active FROM users WHERE id = %(id)s AND active = %(active)s",
            {"active": True, "id": 1},
            ("SELECT id, active FROM users WHERE id = ? AND active = ?", [1, True]),
        ),
    ],
)
def test_execute_returns_rows_and_types(
    request_sql: str,
    request_values: dict[str, object] | None,
    expected_execute_args: tuple[object, ...],
) -> None:
    adapter = TrinoAdapter()
    request = MagicMock()
    request.sql = request_sql
    request.values = request_values
    request.cancellation_token = None
    request.team.pk = 1
    request.source.id = "source-id"
    request.settings.max_execution_time = 30
    request.timings.measure.return_value.__enter__.return_value = None
    request.timings.measure.return_value.__exit__.return_value = None
    cursor = MagicMock()
    cursor.fetchmany.return_value = [(1, True)]
    cursor.description = [("id", "bigint"), ("active", "boolean")]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    connection_context = MagicMock()
    connection_context.__enter__.return_value = connection

    with (
        patch.object(adapter, "validate_source_config", return_value=(MagicMock(), MagicMock())),
        patch(
            "products.warehouse_sources.backend.facade.source_management.connect_trino",
            return_value=connection_context,
        ),
        query_stats_scope() as stats,
    ):
        starts: list[bool] = []
        stats.query_start_listeners.append(lambda: starts.append(True))
        result = adapter.execute(request)

    cursor.execute.assert_called_once_with(*expected_execute_args)
    assert starts == [True]
    cursor.fetchmany.assert_called_once_with(1_000_001)
    assert result.results == [(1, True)]
    assert result.print_columns == ["id", "active"]
    assert result.types == [("id", "Nullable(Int64)"), ("active", "Nullable(Bool)")]


def test_cancellation_during_prepare_prevents_starting_the_main_query() -> None:
    import json
    import threading
    from contextlib import nullcontext

    import requests
    from trino.dbapi import connect

    from posthog.hogql.direct_sql.trino_adapter import TrinoQueryRequest, execute_trino_query
    from posthog.hogql.timings import HogQLTimings

    polled = threading.Event()
    statements: list[str] = []
    session = requests.Session()

    def cancelled(*args: object) -> bool:
        polled.set()
        return True

    def send(request: requests.PreparedRequest, **kwargs: object) -> requests.Response:
        body = request.body
        statements.append(body.decode() if isinstance(body, bytes) else str(body))
        assert polled.wait(2)
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(
            {"id": "prepare", "infoUri": "https://trino.example.com/query", "stats": {}, "data": []}
        ).encode()
        return response

    connection = connect(host="trino.example.com", user="test", http_session=session, legacy_prepared_statements=True)
    with (
        patch.object(session, "send", side_effect=send),
        patch("posthog.hogql.direct_sql.trino_adapter.is_direct_query_cancellation_requested", side_effect=cancelled),
        pytest.raises(ExposedHogQLError, match="Query canceled"),
    ):
        execute_trino_query(
            TrinoQueryRequest(
                sql="SELECT %(value)s",
                values={"value": 1},
                timeout_seconds=10,
                timings=HogQLTimings(),
                team_id=1,
                cancellation_token="token",
            ),
            nullcontext(connection),
        )
    assert len(statements) == 1
    assert statements[0].startswith("PREPARE ")


def test_bounded_request_times_out_instead_of_racing_a_near_expired_deadline() -> None:
    # A request issued with little time left on the deadline used to get a sub-second socket
    # timeout and fail with a confusing network error instead of the intended clean message.
    connection = MagicMock()
    connection.cursor.return_value = MagicMock()
    session = MagicMock()
    connection._http_session = session
    original_request = session.request

    with bounded_trino_cursor(connection, timeout_seconds=60) as (_, watchdog):
        watchdog.deadline = time.monotonic() + 0.5
        with pytest.raises(ExposedHogQLError, match=DIRECT_TRINO_TIMEOUT_ERROR):
            session.request("GET", "https://trino.example.com/v1/statement/abc")

    original_request.assert_not_called()


@override_settings(CLOUD_DEPLOYMENT="US", MANAGED_WAREHOUSE_INGRESS_IPS="10.1.0.1")
def test_validate_source_config_accepts_the_teams_managed_warehouse() -> None:
    # A managed warehouse host resolves to a private load balancer address. The host check
    # exempts it only when the caller names the port and the source type.
    host = "acme.dw.us.postwh.com"
    source = MagicMock(direct_engine="trino")
    team = MagicMock(pk=1)
    config = MagicMock(host=host, port=443)

    with (
        patch("posthog.hogql.direct_sql.trino_adapter.is_direct_capable", return_value=True),
        patch("posthog.hogql.direct_sql.trino_adapter.parse_direct_source_config", return_value=config),
        patch(f"{_MIXINS_MODULE}.socket.getaddrinfo", return_value=[(None, None, None, None, ("10.1.0.1", 0))]),
        patch(f"{_MIXINS_MODULE}._managed_warehouse_organization_id", return_value="org-1"),
        patch(
            "products.managed_warehouse.backend.facade.api.get_managed_warehouse_target",
            return_value=ManagedWarehouseTarget(host=host, ports=frozenset({443})),
        ),
    ):
        _, validated_config = TrinoAdapter().validate_source_config(source, team)

    assert validated_config is config
