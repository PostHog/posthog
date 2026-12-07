//! Metric names and label helpers.

use std::sync::Arc;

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

const MAX_ACTION_LABEL_LEN: usize = 64;

/// The `action` label of a call. The value comes from the caller, so anything
/// outside `[a-z0-9_.]` or longer than 64 bytes becomes `other`.
pub fn action_label(raw: Option<&str>) -> Arc<str> {
    match raw {
        Some(value)
            if !value.is_empty()
                && value.len() <= MAX_ACTION_LABEL_LEN
                && value.bytes().all(|b| {
                    b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'.'
                }) =>
        {
            Arc::from(value)
        }
        Some(_) => Arc::from("other"),
        None => Arc::from("none"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_action_label() {
        let cases = [
            (Some("source.get_schemas"), "source.get_schemas"),
            (Some("cdc.check_prerequisites"), "cdc.check_prerequisites"),
            (Some("Source.Get"), "other"),
            (Some("a b"), "other"),
            (Some(""), "other"),
            (None, "none"),
        ];
        for (raw, expected) in cases {
            assert_eq!(&*action_label(raw), expected, "{raw:?}");
        }
        assert_eq!(&*action_label(Some(&"a".repeat(65))), "other");
    }
}
