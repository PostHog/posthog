//! Ingestion settings for the worker health registry in
//! `common-worker-routing`.

use std::time::Duration;

use common_worker_routing::worker_registry::{HealthConfig, RegistrySettings};

use crate::config::Config;

pub use common_worker_routing::worker_registry::{
    MembershipChange, RegistryObserver, WorkerHealthSnapshot, WorkerId, WorkerRegistry, WorkerState,
};

/// Prefix of the registry and discovery metrics. Dashboards and alerts use
/// these names, so don't change it.
pub const METRIC_PREFIX: &str = "ingestion_consumer";

pub struct WorkerRegistryConfig {
    pub probe_interval: Duration,
    pub dead_declaration: Duration,
    pub passive_window: Duration,
    pub passive_error_threshold: f64,
    pub passive_min_samples: usize,
    pub degraded_hold: Duration,
    pub min_state_duration: Duration,
    pub probe_failure_threshold: u32,
    pub drain_timeout: Duration,
}

impl From<&Config> for WorkerRegistryConfig {
    fn from(c: &Config) -> Self {
        Self {
            probe_interval: Duration::from_millis(c.worker_probe_interval_ms),
            dead_declaration: Duration::from_millis(c.worker_dead_declaration_ms),
            passive_window: Duration::from_millis(c.worker_passive_window_ms),
            passive_error_threshold: c.worker_passive_error_threshold,
            passive_min_samples: c.worker_passive_min_samples,
            degraded_hold: Duration::from_millis(c.worker_degraded_hold_ms),
            min_state_duration: Duration::from_millis(c.worker_min_state_duration_ms),
            probe_failure_threshold: c.worker_probe_failure_threshold,
            drain_timeout: Duration::from_millis(c.worker_drain_timeout_ms),
        }
    }
}

/// Ingestion workers answer `GET /_ready`, so the default HTTP probe applies.
impl From<WorkerRegistryConfig> for RegistrySettings {
    fn from(c: WorkerRegistryConfig) -> Self {
        let health = HealthConfig {
            probe_interval: c.probe_interval,
            dead_declaration: c.dead_declaration,
            passive_window: c.passive_window,
            passive_error_threshold: c.passive_error_threshold,
            passive_min_samples: c.passive_min_samples,
            degraded_hold: c.degraded_hold,
            min_state_duration: c.min_state_duration,
            probe_failure_threshold: c.probe_failure_threshold,
            drain_timeout: c.drain_timeout,
        };
        RegistrySettings::new(health, METRIC_PREFIX)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_registry_metrics_keep_the_ingestion_consumer_names() {
        let config = WorkerRegistryConfig {
            probe_interval: Duration::from_millis(50),
            dead_declaration: Duration::from_millis(100),
            passive_window: Duration::from_millis(500),
            passive_error_threshold: 0.5,
            passive_min_samples: 3,
            degraded_hold: Duration::from_millis(50),
            min_state_duration: Duration::ZERO,
            probe_failure_threshold: 2,
            drain_timeout: Duration::from_secs(5),
        };
        let metrics = RegistrySettings::from(config).metrics;

        let names = [
            &metrics.worker_health_state,
            &metrics.worker_state_transitions_total,
            &metrics.worker_membership_total,
            &metrics.worker_passive_error_rate,
            &metrics.worker_probe_duration_seconds,
            &metrics.discovery_workers,
        ]
        .map(|name| name.to_string());
        assert_eq!(
            names,
            [
                "ingestion_consumer_worker_health_state",
                "ingestion_consumer_worker_state_transitions_total",
                "ingestion_consumer_worker_membership_total",
                "ingestion_consumer_worker_passive_error_rate",
                "ingestion_consumer_worker_probe_duration_seconds",
                "ingestion_consumer_discovery_workers",
            ]
        );
    }
}
