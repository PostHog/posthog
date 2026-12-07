import uuid
import threading
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING

import pytest
from unittest.mock import patch

from posthog.schema import HogQLQueryModifiers

from posthog import settings
from posthog.clickhouse.cancel import _MATCHES_CLIENT_QUERY_ID, _query_id_prefix, cancel_query_on_cluster
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.execute import validated_client_query_id
from posthog.clickhouse.query_tagging import tags_context
from posthog.errors import CHQueryErrorQueryWasCancelled
from posthog.models.event.new_events_schema import events_route_scope
from posthog.test.waiting import wait_until

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.mark.parametrize(
    "events_online,events_offline,running_cluster,expected_kill_hosts,legacy_unavailable",
    [
        (None, None, "legacy", ["initiator.example.com"], False),
        ("events.example.com", None, "legacy", ["initiator.example.com"], False),
        ("events.example.com", None, "events", ["initiator.example.com"], False),
        (None, "events-offline.example.com", "events", ["initiator.example.com"], False),
        (None, None, None, ["legacy.example.com"], False),
        ("events.example.com", None, None, ["legacy.example.com", "events.example.com"], False),
        ("events.example.com", None, None, ["events.example.com"], True),
        (None, None, None, [], True),
    ],
)
def test_cancellation_finds_the_query_regardless_of_the_current_schema(
    monkeypatch: pytest.MonkeyPatch,
    events_online: str | None,
    events_offline: str | None,
    running_cluster: str | None,
    expected_kill_hosts: list[str],
    legacy_unavailable: bool,
) -> None:
    monkeypatch.setattr(settings, "CLICKHOUSE_HOST", "legacy.example.com")
    monkeypatch.setattr(settings, "CLICKHOUSE_CLUSTER", "legacy")
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_CLUSTER", "events")
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_ONLINE_HOST", events_online)
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_OFFLINE_HOST", events_offline)
    monkeypatch.setattr(settings, "CLICKHOUSE_FALLBACK_CANCEL_QUERY_ON_CLUSTER", True)
    kills: list[tuple[str, str, dict[str, str]]] = []

    @contextmanager
    def connect(*, host: str, **_kwargs: object) -> "Iterator[str]":
        if legacy_unavailable and host == "legacy.example.com":
            raise ConnectionError("Legacy cluster unavailable")
        yield host

    def execute(query: str, params: dict[str, str], *, sync_client: str) -> list[list[str]]:
        if query.lstrip().startswith("SELECT"):
            assert params["query_id_prefix"] == "42_requested_"
            expected_host = "legacy.example.com" if params["cluster"] == "legacy" else events_online or events_offline
            assert sync_client == expected_host
            if params["cluster"] == running_cluster:
                return [["initiator.example.com", "42_requested_suffix"]]
            return []
        kills.append((sync_client, query, params))
        return []

    with (
        events_route_scope(HogQLQueryModifiers(useNewEventsSchema=running_cluster != "events")),
        patch("posthog.clickhouse.cancel.default_client", side_effect=connect),
        patch("posthog.clickhouse.cancel.sync_execute", side_effect=execute),
        pytest.raises(ConnectionError) if legacy_unavailable else nullcontext(),
    ):
        cancel_query_on_cluster(42, "requested")

    assert [host for host, _query, _params in kills] == expected_kill_hosts
    if running_cluster:
        assert kills[0][1] == "KILL QUERY WHERE query_id=%(query_id)s SETTINGS max_execution_time = 5"
        assert kills[0][2] == {"query_id": "42_requested_suffix"}
    else:
        for host, query, params in kills:
            cluster = "legacy" if host == "legacy.example.com" else "events"
            assert f"KILL QUERY ON CLUSTER '{cluster}'" in query
            assert params == {"query_id_prefix": "42_requested_"}


CANCEL_TEST_TEAM_ID = 987654


def _client_query_id_names() -> dict[str, str | int]:
    token = uuid.uuid4().hex
    return {"team": CANCEL_TEST_TEAM_ID, "token": token, "token_start": token[:8], "uuid": str(uuid.uuid4())}


def _running_queries(query_id_prefix: str) -> list[tuple[str, int]]:
    return sync_execute(
        "SELECT query_id, is_cancelled FROM system.processes WHERE startsWith(query_id, %(prefix)s)",
        {"prefix": query_id_prefix},
    )


@pytest.mark.parametrize(
    "running_client_query_id,cancelled_client_query_id,matches",
    [
        ("{token}", "{token}", True),
        ("cache_{team}_{token}", "cache_{team}_{token}", True),
        ("cache_{team}_{token}", "cache", False),
        ("cache_{team}_{token}", "cache_{team}", False),
        ("{token}", "{token_start}", False),
        ("{uuid}-tile-0-", "{uuid}-tile-0-", True),
        ("{uuid}-tile-0-", "{uuid}", False),
        ("cache_{team}_{token}-shared-link:7", "cache_{team}_{token}", False),
        (None, "None", False),
        (None, None, False),
    ],
)
def test_cancellation_matches_only_the_query_id_built_for_that_client_query_id(
    running_client_query_id: str | None,
    cancelled_client_query_id: str | None,
    matches: bool,
) -> None:
    names = _client_query_id_names()
    running = running_client_query_id.format(**names) if running_client_query_id else None
    cancelled = cancelled_client_query_id.format(**names) if cancelled_client_query_id else None
    with tags_context(team_id=CANCEL_TEST_TEAM_ID, client_query_id=running):
        running_query_id = validated_client_query_id()

    query_id_prefix = _query_id_prefix(CANCEL_TEST_TEAM_ID, cancelled)
    # nosemgrep: clickhouse-fstring-param-audit - the only interpolation is the predicate constant from cancel.py
    matched = query_id_prefix is not None and sync_execute(
        f"SELECT {_MATCHES_CLIENT_QUERY_ID} FROM (SELECT %(query_id)s AS query_id)",
        {"query_id": running_query_id, "query_id_prefix": query_id_prefix},
    ) == [(1,)]

    assert matched == matches


@pytest.mark.parametrize(
    "running_client_query_id,stops",
    [
        ("{token}", True),
        ("{token}_{token_start}", False),
    ],
)
def test_cancellation_stops_only_the_query_with_that_client_query_id(
    monkeypatch: pytest.MonkeyPatch,
    running_client_query_id: str,
    stops: bool,
) -> None:
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_ONLINE_HOST", None)
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_OFFLINE_HOST", None)
    monkeypatch.setattr(settings, "CLICKHOUSE_FALLBACK_CANCEL_QUERY_ON_CLUSTER", True)
    names = _client_query_id_names()
    running = running_client_query_id.format(**names)
    running_prefix = f"{CANCEL_TEST_TEAM_ID}_{running}_"
    errors: list[Exception] = []

    def run_slow_query() -> None:
        try:
            with tags_context(team_id=CANCEL_TEST_TEAM_ID, client_query_id=running):
                sync_execute(
                    "SELECT sleepEachRow(0.05) FROM numbers(1200) SETTINGS max_block_size = 1, max_execution_time = 90"
                )
        except Exception as error:
            errors.append(error)

    query_thread = threading.Thread(target=run_slow_query, daemon=True)
    query_thread.start()
    try:
        wait_until(lambda: bool(_running_queries(running_prefix)), timeout=10, message="the slow query never started")

        cancel_query_on_cluster(CANCEL_TEST_TEAM_ID, str(names["token"]))

        if stops:
            query_thread.join(timeout=10)
            assert not query_thread.is_alive()
            assert len(errors) == 1 and isinstance(errors[0], CHQueryErrorQueryWasCancelled), errors
        else:
            assert [is_cancelled for _query_id, is_cancelled in _running_queries(running_prefix)] == [0]
    finally:
        sync_execute("KILL QUERY WHERE startsWith(query_id, %(prefix)s) SYNC", {"prefix": running_prefix})
        query_thread.join(timeout=10)
