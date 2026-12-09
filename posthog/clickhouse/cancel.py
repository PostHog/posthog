from collections import defaultdict
from collections.abc import Iterable

from statshog.defaults.django import statsd

from posthog import settings
from posthog.api.services.query import logger
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import default_client
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.settings import CLICKHOUSE_DATABASE

# The pooled clients run with an effectively unbounded send/receive timeout, so a kill issued through them
# would hold the caller's thread for as long as a stalled node stays silent. A kill is cleanup and its
# statements carry their own max_execution_time, so its sockets get a short bound instead.
_SEND_RECEIVE_TIMEOUT_SECONDS = 15

_UNTAGGED_CLIENT_QUERY_ID = str(None)

_MATCHES_CLIENT_QUERY_IDS = (
    "arrayExists(prefix -> startsWith(query_id, prefix) AND position(query_id, '_', length(prefix) + 1) = 0, "
    "%(query_id_prefixes)s)"
)


def _clusters_that_may_own_the_query() -> dict[str, str]:
    # Cancel requests do not carry the query's schema override, so either cluster can own the query.
    clusters = {settings.CLICKHOUSE_CLUSTER: settings.CLICKHOUSE_HOST}
    events_host = settings.CLICKHOUSE_EVENTS_ONLINE_HOST or settings.CLICKHOUSE_EVENTS_OFFLINE_HOST
    if events_host:
        clusters[settings.CLICKHOUSE_EVENTS_CLUSTER] = events_host
    return clusters


def _query_id_prefix(team_id: int, client_query_id: str | None) -> str | None:
    if not client_query_id or client_query_id == _UNTAGGED_CLIENT_QUERY_ID:
        return None
    return f"{team_id}_{client_query_id}_"


def cancel_query_on_cluster(team_id: int, client_query_id: str | None) -> None:
    cancel_queries_on_cluster(team_id, [client_query_id])


def cancel_queries_on_cluster(team_id: int, client_query_ids: Iterable[str | None]) -> None:
    query_id_prefixes = sorted(
        {prefix for client_query_id in client_query_ids if (prefix := _query_id_prefix(team_id, client_query_id))}
    )
    if not query_id_prefixes:
        return
    with tags_context(team_id=team_id, product=Product.INTERNAL, feature=Feature.QUERY_CANCELLATION):
        _kill_queries_on_cluster(team_id, query_id_prefixes)


def _kill_queries_on_cluster(team_id: int, query_id_prefixes: list[str]) -> None:
    clusters = _clusters_that_may_own_the_query()
    statsd.incr("clickhouse.query.cancellation.requested", len(query_id_prefixes), tags={"team_id": team_id})

    query_ids_by_host = _find_running_queries(team_id, clusters, query_id_prefixes)
    found = {_matched_prefix(query_id) for query_ids in query_ids_by_host.values() for query_id in query_ids}
    unmatched = [prefix for prefix in query_id_prefixes if prefix not in found]

    cancellation_error: Exception | None = None
    for host, query_ids in query_ids_by_host.items():
        try:
            with default_client(host=host, send_receive_timeout=_SEND_RECEIVE_TIMEOUT_SECONDS) as client:
                result = sync_execute(
                    "KILL QUERY WHERE query_id IN %(query_ids)s SETTINGS max_execution_time = 5",
                    {"query_ids": tuple(query_ids)},
                    sync_client=client,
                )
        except Exception as exc:
            cancellation_error = exc
            continue
        logger.info("Cancelled queries %s for team %s, result: %s", query_ids, team_id, result)
        statsd.incr("clickhouse.query.cancellation.ok", len(query_ids), tags={"team_id": team_id})

    if unmatched and settings.CLICKHOUSE_FALLBACK_CANCEL_QUERY_ON_CLUSTER:
        cancellation_error = _kill_on_clusters(team_id, clusters, unmatched) or cancellation_error

    if cancellation_error is not None:
        raise cancellation_error


def _matched_prefix(query_id: str) -> str:
    return query_id[: query_id.rindex("_") + 1]


def _find_running_queries(
    team_id: int, clusters: dict[str, str], query_id_prefixes: list[str]
) -> defaultdict[str, list[str]]:
    unmatched = set(query_id_prefixes)
    query_ids_by_host: defaultdict[str, list[str]] = defaultdict(list)
    for cluster, lookup_host in clusters.items():
        try:
            with default_client(
                host=lookup_host, database=CLICKHOUSE_DATABASE, send_receive_timeout=_SEND_RECEIVE_TIMEOUT_SECONDS
            ) as client:
                # nosemgrep: clickhouse-fstring-param-audit - the only interpolation is the module constant predicate
                rows = sync_execute(
                    f"""
                    SELECT FQDN(), query_id
                    FROM clusterAllReplicas(%(cluster)s, system.processes)
                    WHERE {_MATCHES_CLIENT_QUERY_IDS}
                    SETTINGS max_execution_time = 2, skip_unavailable_shards = 1
                    """,
                    {"cluster": cluster, "query_id_prefixes": sorted(unmatched)},
                    sync_client=client,
                )
        except Exception as e:
            logger.info("Failed to find initiator hosts for queries %s: %s", sorted(unmatched), e)
            statsd.incr("clickhouse.query.cancellation.no_initiator_host", tags={"team_id": team_id})
            continue
        for host, query_id in rows:
            query_ids_by_host[host].append(query_id)
            unmatched.discard(_matched_prefix(query_id))
        if not unmatched:
            break
    return query_ids_by_host


def _kill_on_clusters(team_id: int, clusters: dict[str, str], query_id_prefixes: list[str]) -> Exception | None:
    logger.debug("No initiator host found for queries %s, cancelling them on cluster", query_id_prefixes)
    cancellation_error: Exception | None = None
    for cluster, lookup_host in clusters.items():
        try:
            with default_client(
                host=lookup_host, database=CLICKHOUSE_DATABASE, send_receive_timeout=_SEND_RECEIVE_TIMEOUT_SECONDS
            ) as client:
                # nosemgrep: clickhouse-fstring-param-audit - cluster is a cluster name from settings and the predicate a module constant
                result = sync_execute(
                    f"KILL QUERY ON CLUSTER '{cluster}' WHERE {_MATCHES_CLIENT_QUERY_IDS} SETTINGS max_execution_time = 10, skip_unavailable_shards=1",
                    {"query_id_prefixes": query_id_prefixes},
                    sync_client=client,
                )
        except Exception as exc:
            cancellation_error = exc
            continue
        logger.info("Cancelled queries %s for team %s, result: %s", query_id_prefixes, team_id, result)
        statsd.incr("clickhouse.query.cancellation.on_cluster", tags={"team_id": team_id})
    return cancellation_error
