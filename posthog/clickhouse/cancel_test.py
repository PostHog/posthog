import uuid
import threading
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING

import pytest
from unittest.mock import patch

from posthog.schema import HogQLQueryModifiers

from posthog import settings
from posthog.clickhouse.cancel import (
    _MATCHES_CLIENT_QUERY_IDS,
    _query_id_prefix,
    cancel_queries_on_cluster,
    cancel_query_on_cluster,
)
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
    kills: list[tuple[str, str, dict[str, object]]] = []

    @contextmanager
    def connect(*, host: str, **_kwargs: object) -> "Iterator[str]":
        if legacy_unavailable and host == "legacy.example.com":
            raise ConnectionError("Legacy cluster unavailable")
        yield host

    def execute(query: str, params: dict[str, object], *, sync_client: str) -> list[list[str]]:
        if query.lstrip().startswith("SELECT"):
            assert params["query_id_prefixes"] == ["42_requested_"]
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
        assert kills[0][1] == "KILL QUERY WHERE query_id IN %(query_ids)s SETTINGS max_execution_time = 5"
        assert kills[0][2] == {"query_ids": ("42_requested_suffix",)}
    else:
        for host, query, params in kills:
            cluster = "legacy" if host == "legacy.example.com" else "events"
            assert f"KILL QUERY ON CLUSTER '{cluster}'" in query
            assert params == {"query_id_prefixes": ["42_requested_"]}


_THREE_QUERIES_ON_TWO_HOSTS = [
    ["first.example.com", "42_a_x1"],
    ["second.example.com", "42_b_x2"],
    ["first.example.com", "42_c_x3"],
]


@pytest.mark.parametrize(
    "running,failing_host,expected_kills",
    [
        (
            _THREE_QUERIES_ON_TWO_HOSTS,
            None,
            [
                ("first.example.com", "KILL QUERY", {"query_ids": ("42_a_x1", "42_c_x3")}),
                ("second.example.com", "KILL QUERY", {"query_ids": ("42_b_x2",)}),
            ],
        ),
        (
            _THREE_QUERIES_ON_TWO_HOSTS,
            "first.example.com",
            [
                ("first.example.com", "KILL QUERY", {"query_ids": ("42_a_x1", "42_c_x3")}),
                ("second.example.com", "KILL QUERY", {"query_ids": ("42_b_x2",)}),
            ],
        ),
        (
            [["first.example.com", "42_a_x1"]],
            None,
            [
                ("first.example.com", "KILL QUERY", {"query_ids": ("42_a_x1",)}),
                ("legacy.example.com", "KILL QUERY ON CLUSTER 'legacy'", {"query_id_prefixes": ["42_b_", "42_c_"]}),
            ],
        ),
    ],
)
def test_cancellation_kills_all_matched_queries_with_one_lookup(
    monkeypatch: pytest.MonkeyPatch,
    running: list[list[str]],
    failing_host: str | None,
    expected_kills: list[tuple[str, str, dict[str, object]]],
) -> None:
    monkeypatch.setattr(settings, "CLICKHOUSE_HOST", "legacy.example.com")
    monkeypatch.setattr(settings, "CLICKHOUSE_CLUSTER", "legacy")
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_ONLINE_HOST", None)
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_OFFLINE_HOST", None)
    monkeypatch.setattr(settings, "CLICKHOUSE_FALLBACK_CANCEL_QUERY_ON_CLUSTER", True)
    lookups: list[object] = []
    kills: list[tuple[str, str, dict[str, object]]] = []

    @contextmanager
    def connect(*, host: str, **_kwargs: object) -> "Iterator[str]":
        yield host

    def execute(query: str, params: dict[str, object], *, sync_client: str) -> list[list[str]]:
        if query.lstrip().startswith("SELECT"):
            lookups.append(params["query_id_prefixes"])
            return running
        kills.append((sync_client, query, params))
        if sync_client == failing_host:
            raise ConnectionError("Initiator unavailable")
        return []

    with (
        patch("posthog.clickhouse.cancel.default_client", side_effect=connect),
        patch("posthog.clickhouse.cancel.sync_execute", side_effect=execute),
        pytest.raises(ConnectionError) if failing_host else nullcontext(),
    ):
        cancel_queries_on_cluster(42, ["c", "a", "b", "a", None])

    assert lookups == [["42_a_", "42_b_", "42_c_"]]
    assert [(host, query[: query.index(" WHERE")], params) for host, query, params in kills] == expected_kills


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
        f"SELECT {_MATCHES_CLIENT_QUERY_IDS} FROM (SELECT %(query_id)s AS query_id)",
        {"query_id": running_query_id, "query_id_prefixes": [query_id_prefix]},
    ) == [(1,)]

    assert matched == matches


@pytest.mark.parametrize(
    "running_client_query_ids,cancelled_client_query_ids,stopped",
    [
        (["{token}"], ["{token}"], [True]),
        (["{token}_{token_start}"], ["{token}"], [False]),
        (
            ["{token}-tile-0-", "{token}-tile-1-", "{token}-tile-2-"],
            ["{token}-tile-0-", "{token}-tile-1-"],
            [True, True, False],
        ),
    ],
)
def test_cancellation_stops_only_the_queries_with_those_client_query_ids(
    monkeypatch: pytest.MonkeyPatch,
    running_client_query_ids: list[str],
    cancelled_client_query_ids: list[str],
    stopped: list[bool],
) -> None:
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_ONLINE_HOST", None)
    monkeypatch.setattr(settings, "CLICKHOUSE_EVENTS_OFFLINE_HOST", None)
    monkeypatch.setattr(settings, "CLICKHOUSE_FALLBACK_CANCEL_QUERY_ON_CLUSTER", True)
    names = _client_query_id_names()
    running = [client_query_id.format(**names) for client_query_id in running_client_query_ids]
    running_prefixes = [f"{CANCEL_TEST_TEAM_ID}_{client_query_id}_" for client_query_id in running]
    errors: dict[str, list[Exception]] = {client_query_id: [] for client_query_id in running}

    def run_slow_query(client_query_id: str) -> None:
        try:
            with tags_context(team_id=CANCEL_TEST_TEAM_ID, client_query_id=client_query_id):
                sync_execute(
                    "SELECT sleepEachRow(0.05) FROM numbers(1200) SETTINGS max_block_size = 1, max_execution_time = 90"
                )
        except Exception as error:
            errors[client_query_id].append(error)

    query_threads = [
        threading.Thread(target=run_slow_query, args=(client_query_id,), daemon=True) for client_query_id in running
    ]
    for query_thread in query_threads:
        query_thread.start()
    try:
        wait_until(
            lambda: all(_running_queries(prefix) for prefix in running_prefixes),
            timeout=10,
            message="the slow queries never started",
        )

        cancel_queries_on_cluster(
            CANCEL_TEST_TEAM_ID, [client_query_id.format(**names) for client_query_id in cancelled_client_query_ids]
        )

        for query_thread, client_query_id, prefix, stops in zip(query_threads, running, running_prefixes, stopped):
            if stops:
                query_thread.join(timeout=10)
                assert not query_thread.is_alive()
                failures = errors[client_query_id]
                assert len(failures) == 1 and isinstance(failures[0], CHQueryErrorQueryWasCancelled), failures
            else:
                assert [is_cancelled for _query_id, is_cancelled in _running_queries(prefix)] == [0]
    finally:
        for prefix in running_prefixes:
            sync_execute("KILL QUERY WHERE startsWith(query_id, %(prefix)s) SYNC", {"prefix": prefix})
        for query_thread in query_threads:
            query_thread.join(timeout=10)
