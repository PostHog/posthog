from prometheus_client import Counter, Histogram

from posthog.clickhouse.query_tagging import get_query_tag_value

# On the default registry, because web pods, Celery workers and Temporal workers all serve a
# scrape endpoint. A push to the Pushgateway is a synchronous HTTP request that replaces the
# whole group, so it would put the gateway in the path of every query and keep only the last
# observation.
QUERY_CACHE_HIT_COUNTER = Counter(
    name="posthog_query_cache_hit_total",
    documentation="Whether we could fetch the query from the cache or not.",
    labelnames=["cache_hit", "trigger"],
)

QUERY_CACHE_WRITE_COUNTER = Counter(
    name="posthog_query_cache_write_total",
    documentation="When a query result was persisted in the cache.",
)

QUERY_CACHE_WRITE_BYTES_COUNTER = Counter(
    name="posthog_query_cache_write_bytes_total",
    documentation="Total bytes written to cache (uncompressed JSON)",
)

QUERY_CACHE_WRITE_SIZE_HISTOGRAM = Histogram(
    name="posthog_query_cache_write_size_bytes",
    documentation="Distribution of cache write data sizes in bytes (uncompressed JSON)",
    buckets=[
        100,  # Small responses < 100B
        1000,  # 100B - 1KB
        10000,  # 1KB - 10KB
        100000,  # 10KB - 100KB
        1000000,  # 100KB - 1MB
        10000000,  # 1MB - 10MB
        100000000,  # 10MB - 100MB
        float("inf"),
    ],
)


def is_cache_warming() -> bool:
    return (get_query_tag_value("trigger") or "").startswith("warming")


def count_query_cache_hit(hit: str, trigger: str = "") -> None:
    """Count cache hit/miss, excluding cache warming requests."""
    if is_cache_warming():
        return

    QUERY_CACHE_HIT_COUNTER.labels(cache_hit=hit, trigger=trigger).inc()


def count_cache_write_data(data_size: int) -> None:
    """Count cache write operations and data size metrics."""
    QUERY_CACHE_WRITE_COUNTER.inc()
    QUERY_CACHE_WRITE_BYTES_COUNTER.inc(data_size)
    QUERY_CACHE_WRITE_SIZE_HISTOGRAM.observe(data_size)
