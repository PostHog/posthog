//! Metric names and label helpers.

/// Prefix of the worker registry and discovery metrics from
/// `common-worker-routing`.
pub const METRIC_PREFIX: &str = "connector_router";

/// Counter, labels `method`, `action` and `outcome`: one per call.
pub const REQUESTS_TOTAL: &str = "connector_router_requests_total";
/// Histogram, labels `method`, `action` and `outcome`: call duration.
pub const REQUEST_DURATION_SECONDS: &str = "connector_router_request_duration_seconds";
/// Gauge: workers that can take a call now.
pub const READY_BACKENDS: &str = "connector_router_ready_backends";
/// Counter, label `worker`: forwards sent to each worker.
pub const BACKEND_CALLS_TOTAL: &str = "connector_router_backend_calls_total";
/// Gauge, label `worker`: calls in flight on each worker.
pub const BACKEND_IN_FLIGHT: &str = "connector_router_backend_in_flight";
/// Gauge, label `side` (`listener` or `upstream`): 1 when that side uses TLS,
/// 0 for plaintext.
pub const TRANSPORT_TLS: &str = "connector_router_transport_tls";
/// Histogram, label `method`: response bytes relayed to the caller.
pub const RESPONSE_BYTES: &str = "connector_router_response_bytes";
/// Counter, label `reason`: attempts after the first, by the outcome label of
/// the attempt before (`bounced_*` or `possibly_applied`).
pub const RETRIES_TOTAL: &str = "connector_router_retries_total";
/// Counter: calls refused because their team was at its concurrency cap. No
/// team label, to keep the series count fixed; the log line names the team.
pub const CAP_REJECTIONS_TOTAL: &str = "connector_router_cap_rejections_total";
/// Counter, label `reason`: calls refused with `UNAUTHENTICATED`.
pub const AUTH_FAILURES_TOTAL: &str = "connector_router_auth_failures_total";

/// The `action` label values: the actions of the connector contract
/// (`ConnectorAction` in
/// `products/warehouse_sources/backend/connector_gateway/contract.py`) and
/// the worker's `health` action. A fixed set, so a caller cannot add series.
pub const KNOWN_ACTIONS: [&str; 24] = [
    "source.validate_credentials",
    "source.get_schemas",
    "source.describe_pinned_schema",
    "source.get_endpoint_permissions",
    "source.get_connection_metadata",
    "source.host_checks",
    "source.list_oauth_accounts",
    "source.list_credential_accounts",
    "source.preview_resource",
    "webhook.get_info",
    "webhook.create",
    "webhook.sync_events",
    "webhook.delete",
    "webhook.inputs_updated",
    "cdc.check_prerequisites",
    "cdc.get_status",
    "cdc.setup_resources",
    "cdc.cleanup_resources",
    "cdc.recreate_stream",
    "cdc.alter_tables",
    "destination.check_postgres",
    "destination.check_motherduck",
    "destination.run_test_step",
    "health",
];

/// The `action` label of a call: the first candidate that is a known action,
/// else `unknown`.
pub fn action_label<'a>(candidates: impl IntoIterator<Item = Option<&'a str>>) -> &'static str {
    candidates
        .into_iter()
        .flatten()
        .find_map(|value| KNOWN_ACTIONS.iter().copied().find(|known| *known == value))
        .unwrap_or("unknown")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_action_label() {
        let cases: [(&[Option<&str>], &str); 7] = [
            (&[Some("source.get_schemas")], "source.get_schemas"),
            (&[Some("health")], "health"),
            (
                &[Some("action_1"), Some("cdc.get_status")],
                "cdc.get_status",
            ),
            (&[None, Some("webhook.create")], "webhook.create"),
            (&[Some("source.get_schemas_2")], "unknown"),
            (&[Some("")], "unknown"),
            (&[None], "unknown"),
        ];
        for (candidates, expected) in cases {
            assert_eq!(
                action_label(candidates.iter().copied()),
                expected,
                "{candidates:?}"
            );
        }
    }
}
