//! Configuration from the environment.

use std::net::SocketAddr;
use std::num::NonZeroU64;
use std::str::FromStr;
use std::time::Duration;

use common_worker_routing::{DiscoveryMode, HealthConfig};
use envconfig::Envconfig;

use crate::auth::SigningKeys;
use crate::deadline::DeadlinePolicy;
use crate::limits::{TeamCapOverrides, TeamLimits};
use crate::pool::ChannelSettings;
use crate::service::RouterSettings;

/// How the router checks that a worker is ready.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProbeMode {
    /// `GET http://{worker ip}:{HEALTH_PROBE_PORT}{HEALTH_PROBE_PATH}`.
    Http,
    /// The `health` Flight action on the worker's Flight port.
    Flight,
}

impl FromStr for ProbeMode {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_lowercase().as_str() {
            "http" => Ok(ProbeMode::Http),
            "flight" => Ok(ProbeMode::Flight),
            other => Err(format!(
                "unknown health probe mode '{other}' (expected 'http' or 'flight')"
            )),
        }
    }
}

#[derive(Envconfig, Clone, Debug)]
pub struct Config {
    /// Address of the Flight server.
    #[envconfig(default = "0.0.0.0:8815")]
    pub grpc_address: SocketAddr,

    /// Port of `/_readiness`, `/_liveness` and `/metrics`.
    #[envconfig(default = "8001")]
    pub metrics_port: u16,

    /// `endpointslice` (watch the worker Service) or `static` (`WORKER_URLS`).
    #[envconfig(default = "endpointslice")]
    pub worker_discovery_mode: DiscoveryMode,

    /// Comma-separated worker Flight URLs, for example
    /// `http://localhost:8815`. Static discovery only.
    #[envconfig(default = "")]
    pub worker_urls: String,

    /// The worker Service whose EndpointSlices list the worker pods.
    #[envconfig(default = "connector-gateway-worker")]
    pub worker_service_name: String,

    /// Namespace of the worker Service. Empty reads the pod's own namespace
    /// from the service account mount.
    #[envconfig(default = "")]
    pub worker_namespace: String,

    /// Flight port on the worker pods.
    #[envconfig(default = "8815")]
    pub worker_port: u16,

    /// Calls a worker runs at once. Routing compares in-flight calls per slot.
    #[envconfig(default = "8")]
    pub worker_slots: NonZeroU64,

    /// `http` or `flight`.
    #[envconfig(default = "http")]
    pub health_probe_mode: ProbeMode,

    /// Worker HTTP port that serves the readiness path. HTTP probe only.
    #[envconfig(default = "8001")]
    pub health_probe_port: u16,

    /// Worker readiness path. HTTP probe only.
    #[envconfig(default = "/_readiness")]
    pub health_probe_path: String,

    #[envconfig(default = "1000")]
    pub worker_probe_interval_ms: u64,

    /// Consecutive failed probes that make a worker Unhealthy.
    #[envconfig(default = "2")]
    pub worker_probe_failure_threshold: u32,

    #[envconfig(default = "30000")]
    pub worker_dead_declaration_ms: u64,

    #[envconfig(default = "10000")]
    pub worker_passive_window_ms: u64,

    /// Error rate in the passive window above which a worker steps toward
    /// Unhealthy.
    #[envconfig(default = "0.5")]
    pub worker_passive_error_threshold: f64,

    #[envconfig(default = "5")]
    pub worker_passive_min_samples: usize,

    #[envconfig(default = "2000")]
    pub worker_degraded_hold_ms: u64,

    #[envconfig(default = "1000")]
    pub worker_min_state_duration_ms: u64,

    /// How long a worker that left the pool may finish its calls. Above the
    /// longest action timeout.
    #[envconfig(default = "65000")]
    pub worker_drain_timeout_ms: u64,

    #[envconfig(default = "1000")]
    pub worker_connect_timeout_ms: u64,

    /// HTTP/2 keepalive interval to the workers (0 = off).
    #[envconfig(default = "30")]
    pub worker_keepalive_interval_secs: u64,

    #[envconfig(default = "10")]
    pub worker_keepalive_timeout_secs: u64,

    /// Budget of a call that sends neither `grpc-timeout` nor
    /// `x-connector-deadline-ms`.
    #[envconfig(default = "30000")]
    pub default_deadline_ms: u64,

    /// Largest budget the router accepts from a caller. The longest action
    /// timeout of the connector contract is 60 s.
    #[envconfig(default = "60000")]
    pub max_deadline_ms: u64,

    /// Time kept back from the caller's budget, so the router's
    /// `DEADLINE_EXCEEDED` reaches the caller first.
    #[envconfig(default = "50")]
    pub deadline_margin_ms: u64,

    #[envconfig(default = "1048576")]
    pub max_request_bytes: usize,

    #[envconfig(default = "16777216")]
    pub max_response_bytes: usize,

    /// Close each client connection after this long, so callers spread over
    /// new router pods (0 = off).
    #[envconfig(default = "300")]
    pub grpc_max_connection_age_secs: u64,

    /// HTTP/2 keepalive interval to callers (0 = off).
    #[envconfig(default = "30")]
    pub grpc_keepalive_interval_secs: u64,

    #[envconfig(default = "10")]
    pub grpc_keepalive_timeout_secs: u64,

    /// Time the Flight server has to finish its calls after shutdown starts.
    /// Above the longest action timeout.
    #[envconfig(default = "65")]
    pub grpc_graceful_shutdown_secs: u64,

    /// Bound on the whole shutdown. Keep it below the pod's termination
    /// grace period.
    #[envconfig(default = "75")]
    pub global_shutdown_timeout_secs: u64,

    /// Keys that verify the call tokens: comma-separated, newest first. The
    /// same value as Django's and the worker's. Required.
    #[envconfig(default = "")]
    pub connector_gateway_jwt_secrets: SigningKeys,

    /// Calls one team may have in flight in the region, over all router
    /// replicas. Each replica enforces this divided by `ROUTER_REPLICAS`.
    #[envconfig(default = "60")]
    pub team_concurrency_cap: usize,

    /// Router replicas in the region, to divide the team caps.
    #[envconfig(default = "3")]
    pub router_replicas: usize,

    /// Regional caps of single teams: `team_id:cap` pairs, comma-separated.
    #[envconfig(default = "")]
    pub team_concurrency_overrides: TeamCapOverrides,
}

fn non_zero(secs: u64) -> Option<Duration> {
    (secs > 0).then(|| Duration::from_secs(secs))
}

impl Config {
    pub fn validate(&self) -> Result<(), String> {
        if self.worker_discovery_mode == DiscoveryMode::Static
            && self.static_worker_urls().is_empty()
        {
            return Err("WORKER_URLS is required for static worker discovery".to_string());
        }
        if self.worker_discovery_mode == DiscoveryMode::EndpointSlice
            && self.worker_service_name.is_empty()
        {
            return Err("WORKER_SERVICE_NAME is required for endpointslice discovery".to_string());
        }
        if self.default_deadline_ms > self.max_deadline_ms {
            return Err("DEFAULT_DEADLINE_MS must not be above MAX_DEADLINE_MS".to_string());
        }
        // A call admitted just before shutdown, or sent to a worker just
        // before it left the pool, must be able to run to its deadline.
        if self.max_deadline_ms > self.grpc_graceful_shutdown_secs * 1000 {
            return Err(
                "MAX_DEADLINE_MS must not be above GRPC_GRACEFUL_SHUTDOWN_SECS".to_string(),
            );
        }
        if self.max_deadline_ms > self.worker_drain_timeout_ms {
            return Err("MAX_DEADLINE_MS must not be above WORKER_DRAIN_TIMEOUT_MS".to_string());
        }
        if self.connector_gateway_jwt_secrets.is_empty() {
            return Err("CONNECTOR_GATEWAY_JWT_SECRETS is required".to_string());
        }
        if self.router_replicas == 0 {
            return Err("ROUTER_REPLICAS must be at least 1".to_string());
        }
        if self.grpc_graceful_shutdown_secs >= self.global_shutdown_timeout_secs {
            return Err(
                "GRPC_GRACEFUL_SHUTDOWN_SECS must be below GLOBAL_SHUTDOWN_TIMEOUT_SECS"
                    .to_string(),
            );
        }
        Ok(())
    }

    pub fn static_worker_urls(&self) -> Vec<String> {
        self.worker_urls
            .split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .collect()
    }

    /// The worker namespace, or the pod's own when unset.
    pub fn worker_namespace(&self) -> Result<String, String> {
        if !self.worker_namespace.is_empty() {
            return Ok(self.worker_namespace.clone());
        }
        std::fs::read_to_string("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
            .map(|s| s.trim().to_string())
            .map_err(|e| {
                format!("WORKER_NAMESPACE not set and failed to read from service account: {e}")
            })
    }

    pub fn probe_interval(&self) -> Duration {
        Duration::from_millis(self.worker_probe_interval_ms)
    }

    pub fn health_config(&self) -> HealthConfig {
        HealthConfig {
            probe_interval: self.probe_interval(),
            dead_declaration: Duration::from_millis(self.worker_dead_declaration_ms),
            passive_window: Duration::from_millis(self.worker_passive_window_ms),
            passive_error_threshold: self.worker_passive_error_threshold,
            passive_min_samples: self.worker_passive_min_samples,
            degraded_hold: Duration::from_millis(self.worker_degraded_hold_ms),
            min_state_duration: Duration::from_millis(self.worker_min_state_duration_ms),
            probe_failure_threshold: self.worker_probe_failure_threshold,
            drain_timeout: Duration::from_millis(self.worker_drain_timeout_ms),
        }
    }

    pub fn channel_settings(&self) -> ChannelSettings {
        ChannelSettings {
            connect_timeout: Duration::from_millis(self.worker_connect_timeout_ms),
            keepalive_interval: non_zero(self.worker_keepalive_interval_secs),
            keepalive_timeout: Duration::from_secs(self.worker_keepalive_timeout_secs),
            max_request_bytes: self.max_request_bytes,
            max_response_bytes: self.max_response_bytes,
        }
    }

    pub fn router_settings(&self) -> RouterSettings {
        RouterSettings {
            deadline: DeadlinePolicy {
                default: Duration::from_millis(self.default_deadline_ms),
                max: Duration::from_millis(self.max_deadline_ms),
                margin: Duration::from_millis(self.deadline_margin_ms),
            },
            max_request_bytes: self.max_request_bytes,
            max_response_bytes: self.max_response_bytes,
        }
    }

    /// The per-team caps this replica enforces.
    pub fn team_limits(&self) -> TeamLimits {
        TeamLimits::new(
            self.team_concurrency_cap,
            &self.team_concurrency_overrides,
            self.router_replicas,
        )
    }

    pub fn grpc_max_connection_age(&self) -> Option<Duration> {
        non_zero(self.grpc_max_connection_age_secs)
    }

    pub fn grpc_keepalive_interval(&self) -> Option<Duration> {
        non_zero(self.grpc_keepalive_interval_secs)
    }

    pub fn grpc_keepalive_timeout(&self) -> Duration {
        Duration::from_secs(self.grpc_keepalive_timeout_secs)
    }

    pub fn grpc_graceful_shutdown(&self) -> Duration {
        Duration::from_secs(self.grpc_graceful_shutdown_secs)
    }

    pub fn global_shutdown_timeout(&self) -> Duration {
        Duration::from_secs(self.global_shutdown_timeout_secs)
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use super::*;

    /// The config from `pairs`, on top of the one required variable.
    fn config(pairs: &[(&str, &str)]) -> Result<Config, envconfig::Error> {
        let mut env: HashMap<String, String> = HashMap::from([(
            "CONNECTOR_GATEWAY_JWT_SECRETS".to_string(),
            "test-key".to_string(),
        )]);
        env.extend(pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())));
        Config::init_from_hashmap(&env)
    }

    #[test]
    fn test_defaults_are_valid() {
        let c = config(&[]).unwrap();
        assert!(c.validate().is_ok());
        assert_eq!(c.worker_discovery_mode, DiscoveryMode::EndpointSlice);
        assert_eq!(c.health_probe_mode, ProbeMode::Http);
        assert_eq!(c.health_probe_port, 8001);
        assert_eq!(c.health_probe_path, "/_readiness");
        assert_eq!(c.grpc_max_connection_age(), Some(Duration::from_secs(300)));
        assert_eq!(c.router_settings().max_request_bytes, 1024 * 1024);
        assert_eq!(c.router_settings().max_response_bytes, 16 * 1024 * 1024);
        assert_eq!(c.team_limits().cap(1), 20);
    }

    #[test]
    fn test_team_caps_are_divided_by_the_replicas() {
        let c = config(&[
            ("TEAM_CONCURRENCY_CAP", "100"),
            ("ROUTER_REPLICAS", "4"),
            ("TEAM_CONCURRENCY_OVERRIDES", "2:400,9:1"),
        ])
        .unwrap();
        assert!(c.validate().is_ok());
        let limits = c.team_limits();
        assert_eq!(limits.cap(1), 25);
        assert_eq!(limits.cap(2), 100);
        assert_eq!(limits.cap(9), 1);
        assert_eq!(
            format!("{:?}", c.connector_gateway_jwt_secrets),
            "SigningKeys(1 keys)"
        );
    }

    #[test]
    fn test_validate_rejects() {
        let cases: [&[(&str, &str)]; 10] = [
            &[("CONNECTOR_GATEWAY_JWT_SECRETS", "")],
            &[("CONNECTOR_GATEWAY_JWT_SECRETS", " , ")],
            &[("ROUTER_REPLICAS", "0")],
            &[("WORKER_DISCOVERY_MODE", "static")],
            &[("WORKER_DISCOVERY_MODE", "static"), ("WORKER_URLS", " , ")],
            &[("WORKER_SERVICE_NAME", "")],
            &[("DEFAULT_DEADLINE_MS", "70000")],
            &[("GRPC_GRACEFUL_SHUTDOWN_SECS", "80")],
            &[
                ("MAX_DEADLINE_MS", "70000"),
                ("WORKER_DRAIN_TIMEOUT_MS", "90000"),
            ],
            &[
                ("MAX_DEADLINE_MS", "60000"),
                ("WORKER_DRAIN_TIMEOUT_MS", "30000"),
            ],
        ];
        for pairs in cases {
            assert!(config(pairs).unwrap().validate().is_err(), "{pairs:?}");
        }
    }

    #[test]
    fn test_parse_errors() {
        let cases: [&[(&str, &str)]; 5] = [
            &[("WORKER_SLOTS", "0")],
            &[("TEAM_CONCURRENCY_OVERRIDES", "2=10")],
            &[("TEAM_CONCURRENCY_CAP", "-1")],
            &[("HEALTH_PROBE_MODE", "tcp")],
            &[("WORKER_DISCOVERY_MODE", "dns")],
        ];
        for pairs in cases {
            assert!(config(pairs).is_err(), "{pairs:?}");
        }
    }

    #[test]
    fn test_static_urls_and_zero_durations() {
        let c = config(&[
            ("WORKER_DISCOVERY_MODE", "static"),
            ("WORKER_URLS", "http://a:8815, http://b:8815,"),
            ("GRPC_MAX_CONNECTION_AGE_SECS", "0"),
            ("WORKER_KEEPALIVE_INTERVAL_SECS", "0"),
        ])
        .unwrap();
        assert!(c.validate().is_ok());
        assert_eq!(
            c.static_worker_urls(),
            vec!["http://a:8815", "http://b:8815"]
        );
        assert_eq!(c.grpc_max_connection_age(), None);
        assert_eq!(c.channel_settings().keepalive_interval, None);
    }
}
