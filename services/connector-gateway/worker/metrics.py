from prometheus_client import Counter, Gauge, Histogram

# `outcome` is "ok", a `TransportErrorKind`, "source_error" or "token_refresh". `source_type` is "unknown" until the
# request decodes.
ACTION_TOTAL = Counter(
    "connector_gateway_action_total",
    "Connector gateway calls by action, source type and outcome.",
    ["action", "source_type", "outcome"],
)
ACTION_DURATION_SECONDS = Histogram(
    "connector_gateway_action_duration_seconds",
    "Time from the start of a call to its response.",
    ["action", "outcome"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 15, 30, 60),
)
IN_FLIGHT = Gauge("connector_gateway_in_flight", "Calls that run now.")
CAPACITY = Gauge("connector_gateway_capacity", "Calls that can run at the same time.")
BUSY_TOTAL = Counter("connector_gateway_busy_total", "Calls refused because every slot was in use.")
# 1 when the Flight listener serves TLS, 0 when it serves plaintext gRPC.
TRANSPORT_TLS = Gauge("connector_gateway_worker_transport_tls", "Whether the Flight listener serves TLS.")
