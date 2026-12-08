import os
import threading
from collections.abc import Iterable, Mapping
from hashlib import sha256
from itertools import batched, chain
from math import inf
from time import monotonic
from typing import Any, cast
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from redis import ConnectionPool, Redis, RedisCluster
from redis.backoff import NoBackoff
from redis.client import Pipeline
from redis.cluster import ClusterPipeline
from redis.connection import Connection, SSLConnection, parse_url
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
    MovedError,
    TimeoutError as RedisTimeoutError,
)
from redis.retry import Retry

from posthog.redis import get_client
from posthog.security.oob_domains import matched_oob_domain

type QuotaRedisClient = Redis | RedisCluster

QUOTA_WRITE_BATCH_SIZE = 5_000
QUOTA_WRITE_BUDGET_SECONDS = 30.0
ROWS_SYNCED_LIMIT_KEY = "@posthog/quota-limits/rows_synced"
_ROWS_SYNCED_CLEAR_RETENTION_SECONDS = 86_400
ROWS_SYNCED_WRITE_BATCH_SIZE = 1_000

_QUOTA_REDIS_TIME = """
local timestamp = redis.call('TIME')
local now = timestamp[1] * 1000000 + timestamp[2]
"""

_CLEAR_ROWS_SYNCED_LIMITS = (
    _QUOTA_REDIS_TIME
    + """
local score = string.format('%.0f', now)
for index = 2, #KEYS do
    redis.call('SET', KEYS[index], score, 'EX', ARGV[1])
    redis.call('ZREM', KEYS[1], ARGV[index])
end
"""
)

_ADD_ROWS_SYNCED_LIMITS = """
local cutoff = tonumber(ARGV[1])
for index = 2, #KEYS do
    local cleared = redis.call('GET', KEYS[index])
    if not cleared or tonumber(cleared) < cutoff then
        local token_index = 2 * index - 2
        redis.call('ZADD', KEYS[1], ARGV[token_index + 1], ARGV[token_index])
    end
end
"""

_clients: dict[tuple[str, bool, bool, bool], QuotaRedisClient] = {}
_initialization_locks: dict[tuple[str, bool, bool, bool], threading.Lock] = {}
_lock = threading.Lock()


class QuotaRedisInitializationBusy(RedisConnectionError):
    pass


class _QuotaConnectionPool(ConnectionPool):
    def __init__(self, **connection_kwargs: Any) -> None:
        if matched_oob_domain(connection_kwargs.get("host", "localhost")):
            raise RedisConnectionError("Quota Redis host is not permitted")
        connection_class = connection_kwargs.get("connection_class", Connection)
        if issubclass(connection_class, SSLConnection):
            # redis-py cluster filtering drops ssl_check_hostname before it reaches node pools.
            connection_kwargs.update(ssl_check_hostname=True, ssl_cert_reqs="required")
        super().__init__(**connection_kwargs)


def _close_client(client: QuotaRedisClient) -> None:
    if isinstance(client, RedisCluster):
        nodes = [*client.get_nodes(), *client.nodes_manager.startup_nodes.values()]
        pools = {node.redis_connection.connection_pool for node in nodes if node.redis_connection is not None}
    else:
        pools = {client.connection_pool}
    client.close()
    for pool in pools:
        pool.disconnect()


def clear_quota_redis_clients() -> None:
    with _lock:
        for client in _clients.values():
            _close_client(client)
        _clients.clear()
        _initialization_locks.clear()


def _reset_after_fork() -> None:
    global _lock
    _lock = threading.Lock()
    # Cluster clients have callback cycles: their destructors can run after this hook returns.
    for client in _clients.values():
        if isinstance(client, RedisCluster):
            client._lock = threading.Lock()  # type: ignore[attr-defined] # The cluster lock is absent from redis-py's stubs.
            nodes = [*client.get_nodes(), *client.nodes_manager.startup_nodes.values()]
            pools = [node.redis_connection.connection_pool for node in nodes if node.redis_connection is not None]
        else:
            pools = [client.connection_pool]
        for pool in pools:
            pool._lock = threading.Lock()
            pool._fork_lock = threading.Lock()
            pool.reset()
    _clients.clear()
    _initialization_locks.clear()


os.register_at_fork(after_in_child=_reset_after_fork)


def parse_quota_redis_url(url: str, *, cluster: bool) -> dict[str, Any]:
    """Raises `ValueError` or `ImproperlyConfigured` for a URL the quota client cannot use."""
    options = parse_url(url)
    if cluster and (options.pop("db", 0) != 0 or "path" in options):
        raise ImproperlyConfigured("Quota Redis clusters require TCP connections to database zero")
    return options


def _build_client(url: str, *, cluster: bool, maintenance: bool) -> QuotaRedisClient:
    if settings.TEST:
        return get_client(url)

    options = parse_quota_redis_url(url, cluster=cluster)
    options.update(
        socket_connect_timeout=0.5,
        socket_timeout=5.0 if maintenance else 0.25,
        max_connections=8 if maintenance else 64,
        retry=Retry(NoBackoff(), 0),
        retry_on_timeout=False,
        socket_keepalive=True,
    )
    if not cluster:
        return Redis(connection_pool=_QuotaConnectionPool(**options))

    return RedisCluster(
        # URL mode uses our pool for discovery and every later node, including redirects.
        # Parse options once so URL query parameters cannot override the enforced budgets.
        url=urlsplit(url)._replace(query="").geturl(),
        connection_pool_class=_QuotaConnectionPool,
        **options,
        dynamic_startup_nodes=False,
        cluster_error_retry_attempts=0,
        reinitialize_steps=1,
    )


def _cached_client(key: tuple[str, bool, bool, bool]) -> QuotaRedisClient | None:
    if client := _clients.get(key):
        # redis-py can remove the only discovery seed after a connection failure or pool exhaustion.
        if isinstance(client, RedisCluster) and not client.nodes_manager.startup_nodes:
            return None
        return client
    return None


def _get_client(url: str, *, cluster: bool, maintenance: bool) -> QuotaRedisClient:
    key = (url, cluster, maintenance, settings.TEST)
    if client := _cached_client(key):
        return client
    with _lock:
        initialization_lock = _initialization_locks.setdefault(key, threading.Lock())
    # Discovery for a secondary store must not hold up the authoritative store's initialization.
    if not initialization_lock.acquire(timeout=0.25):
        raise QuotaRedisInitializationBusy("Quota Redis client initialization is busy")
    try:
        if client := _cached_client(key):
            return client
        if previous := _clients.pop(key, None):
            _close_client(previous)
        client = _build_client(url, cluster=cluster, maintenance=maintenance)
        _clients[key] = client
        return client
    finally:
        initialization_lock.release()


def get_secondary_quota_redis_client(*, maintenance: bool = False) -> QuotaRedisClient | None:
    if not settings.QUOTA_LIMITING_REDIS_URL:
        return None
    return _get_client(
        settings.QUOTA_LIMITING_REDIS_URL,
        cluster=settings.QUOTA_LIMITING_REDIS_CLUSTER_ENABLED,
        maintenance=maintenance,
    )


def execute_quota_read_pipeline(pipeline: Pipeline | ClusterPipeline) -> list[Any]:
    if not isinstance(pipeline, ClusterPipeline):
        return pipeline.execute()
    # With redirects allowed, redis-py resends each failed command alone, and each resend waits out the socket timeout.
    try:
        return pipeline.send_cluster_commands(pipeline.command_stack, allow_redirections=False)
    except MovedError:
        # Without redirects, redis-py keeps the stale slot table after MOVED, so refresh it for the next read.
        pipeline.nodes_manager.initialize()
        raise
    finally:
        pipeline.reset()


def _check_quota_write_budget(deadline: float) -> None:
    if monotonic() >= deadline:
        raise RedisTimeoutError("Quota Redis write budget exceeded")


def _eval(client: QuotaRedisClient, script: str, numkeys: int, *args: object) -> Any:
    # RedisCluster supports EVAL at runtime (scripts here keep every key in one hash slot), but its stubs omit it.
    return cast(Redis, client).eval(script, numkeys, *cast(tuple[str], args))


def rows_synced_snapshot_cutoff(client: QuotaRedisClient, keys: Mapping[str, object]) -> int | None:
    if ROWS_SYNCED_LIMIT_KEY not in keys:
        return None
    return cast(int, _eval(client, _QUOTA_REDIS_TIME + "return now", 1, ROWS_SYNCED_LIMIT_KEY))


def _rows_synced_clear_key(token: str) -> str:
    return f"{{{ROWS_SYNCED_LIMIT_KEY}}}:clear:{sha256(token.encode()).hexdigest()}"


def remove_quota_tokens(client: QuotaRedisClient, key: str, tokens: list[str]) -> None:
    if key != ROWS_SYNCED_LIMIT_KEY:
        client.zrem(key, *tokens)
        return
    for token_batch in batched(tokens, ROWS_SYNCED_WRITE_BATCH_SIZE, strict=False):
        _eval(
            client,
            _CLEAR_ROWS_SYNCED_LIMITS,
            1 + len(token_batch),
            key,
            *(_rows_synced_clear_key(token) for token in token_batch),
            _ROWS_SYNCED_CLEAR_RETENTION_SECONDS,
            *token_batch,
        )


def add_rows_synced_quota_batch(client: QuotaRedisClient, tokens: tuple[tuple[str, int], ...], cutoff: int) -> None:
    """Check for explicit clears and write limits atomically, even if the token was absent at snapshot time."""
    _eval(
        client,
        _ADD_ROWS_SYNCED_LIMITS,
        1 + len(tokens),
        ROWS_SYNCED_LIMIT_KEY,
        *(_rows_synced_clear_key(token) for token, _ in tokens),
        cutoff,
        *chain.from_iterable(tokens),
    )


def reconcile_quota_set(
    client: QuotaRedisClient,
    key: str,
    snapshot_tokens: Iterable[str],
    tokens: Mapping[str, int],
    now: float,
    run_deadline: float = inf,
    rows_synced_cutoff: int | None = None,
) -> None:
    deadline = min(monotonic() + QUOTA_WRITE_BUDGET_SECONDS, run_deadline)
    _check_quota_write_budget(deadline)
    client.zremrangebyscore(key, "-inf", now)
    stale_tokens = (token for token in snapshot_tokens if token not in tokens)
    for stale_batch in batched(stale_tokens, QUOTA_WRITE_BATCH_SIZE, strict=False):
        _check_quota_write_budget(deadline)
        client.zrem(key, *stale_batch)
    batch_size = QUOTA_WRITE_BATCH_SIZE if rows_synced_cutoff is None else ROWS_SYNCED_WRITE_BATCH_SIZE
    for token_batch in batched(tokens.items(), batch_size, strict=False):
        _check_quota_write_budget(deadline)
        if rows_synced_cutoff is None:
            client.zadd(key, dict(token_batch))
        else:
            add_rows_synced_quota_batch(client, token_batch, rows_synced_cutoff)
