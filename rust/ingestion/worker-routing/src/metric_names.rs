//! Names of the metrics the registry and discovery emit. Each service passes
//! its own prefix, so its dashboards and alerts keep their metric names.

use std::sync::Arc;

/// Every name is `{prefix}_{suffix}`, built once so emitting a metric only
/// clones an `Arc`.
#[derive(Clone, Debug)]
pub struct MetricNames {
    /// Gauge, labels `worker` and `state`: 1 for the current state, 0 otherwise.
    pub worker_health_state: Arc<str>,
    /// Counter, labels `worker`, `from` and `to`.
    pub worker_state_transitions_total: Arc<str>,
    /// Counter, label `action` (`add`, `drain` or `remove`).
    pub worker_membership_total: Arc<str>,
    /// Gauge, label `worker`.
    pub worker_passive_error_rate: Arc<str>,
    /// Histogram, labels `worker` and `outcome`.
    pub worker_probe_duration_seconds: Arc<str>,
    /// Gauge: the number of workers discovery lists.
    pub discovery_workers: Arc<str>,
}

impl MetricNames {
    pub fn with_prefix(prefix: &str) -> Self {
        let name = |suffix: &str| Arc::from(format!("{prefix}_{suffix}"));
        Self {
            worker_health_state: name("worker_health_state"),
            worker_state_transitions_total: name("worker_state_transitions_total"),
            worker_membership_total: name("worker_membership_total"),
            worker_passive_error_rate: name("worker_passive_error_rate"),
            worker_probe_duration_seconds: name("worker_probe_duration_seconds"),
            discovery_workers: name("discovery_workers"),
        }
    }
}
