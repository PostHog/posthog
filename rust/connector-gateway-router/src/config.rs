//! Configuration from the environment.

use std::net::SocketAddr;
use std::num::NonZeroU64;
use std::str::FromStr;
use std::time::Duration;

use common_worker_routing::{DiscoveryMode, HealthConfig};
use envconfig::Envconfig;

use crate::auth::SigningKeys;
use crate::contract;
use crate::deadline::DeadlinePolicy;
use crate::limits::{TeamCapOverrides, TeamLimits};
use crate::pool::ChannelSettings;
use crate::service::RouterSettings;

/// How the router checks that a worker is ready.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProbeMode {
    /// `Flight` when the router dials workers over TLS, else `Http`: the
    /// Flight probe then checks the same certificate the calls rely on.
    Auto,
    /// `GET http://{worker ip}:{HEALTH_PROBE_PORT}{HEALTH_PROBE_PATH}`.
    Http,
    /// The `health` Flight action on the worker's Flight port.
    Flight,
}

impl FromStr for ProbeMode {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_lowercase().as_str() {
            "auto" => Ok(ProbeMode::Auto),
            "http" => Ok(ProbeMode::Http),
            "flight" => Ok(ProbeMode::Flight),
            other => Err(format!(
                "unknown health probe mode '{other}' (expected 'auto', 'http' or 'flight')"
            )),
        }
    }
}

#[derive(Envconfig, Clone, Debug)]
pub struct Config {
    /// Address of the Flight server. Loopback by default, so a local run in
    /// insecure mode is not reachable from the network; a deployment sets
    /// `0.0.0.0:8815`.
    #[envconfig(default = "127.0.0.1:8815")]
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

    /// `auto`, `http` or `flight`.
    #[envconfig(default = "auto")]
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

    /// How long a worker that left the pool may finish its calls. At least
    /// the largest call budget, the longest hard cap of the contract table.
    #[envconfig(default = "115000")]
    pub worker_drain_timeout_ms: u64,

    #[envconfig(default = "1000")]
    pub worker_connect_timeout_ms: u64,

    /// HTTP/2 keepalive interval to the workers (0 = off). Off by default:
    /// a gRPC C++ server, such as pyarrow's, answers frequent pings on a call
    /// that sends no data with `GOAWAY: too_many_pings`. TCP keepalive and the
    /// call deadline still detect a dead worker.
    #[envconfig(default = "0")]
    pub worker_keepalive_interval_secs: u64,

    #[envconfig(default = "10")]
    pub worker_keepalive_timeout_secs: u64,

    /// Budget of a `ListActions` call that sends neither `grpc-timeout` nor
    /// `x-connector-deadline-ms`. A `DoAction` call uses its action's default
    /// timeout from the contract table.
    #[envconfig(default = "30000")]
    pub default_deadline_ms: u64,

    /// Lowers the largest budget the router accepts from a caller. Unset, it
    /// is the longest hard cap of the contract table, so the two cannot
    /// drift. It may only lower that value.
    pub max_deadline_ms: Option<u64>,

    /// Time kept back from the caller's budget, so the router's
    /// `DEADLINE_EXCEEDED` reaches the caller first.
    #[envconfig(default = "50")]
    pub deadline_margin_ms: u64,

    /// At most `MAX_REQUEST_BYTES` of the contract table, its default.
    #[envconfig(default = "1048576")]
    pub max_request_bytes: usize,

    /// At most `MAX_RESPONSE_BYTES` of the contract table, its default.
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
    /// At least the largest call budget.
    #[envconfig(default = "115")]
    pub grpc_graceful_shutdown_secs: u64,

    /// Bound on the whole shutdown. Keep it below the pod's termination
    /// grace period.
    #[envconfig(default = "125")]
    pub global_shutdown_timeout_secs: u64,

    /// Keys that verify the call tokens: comma-separated, newest first. The
    /// same value as Django's and the worker's. Required unless
    /// `CONNECTOR_GATEWAY_INSECURE_DEV` is set.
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

    /// PEM certificate chain of the Flight server. With the key, the
    /// listener serves TLS; with neither, plaintext.
    #[envconfig(default = "")]
    pub grpc_tls_cert_path: String,

    /// PEM private key of the Flight server.
    #[envconfig(default = "")]
    pub grpc_tls_key_path: String,

    /// PEM CA bundle that signs the worker certificates. With the server
    /// name, the router dials workers over TLS; with neither, plaintext.
    #[envconfig(default = "")]
    pub worker_tls_ca_path: String,

    /// Name every worker certificate must carry. The router dials workers by
    /// pod IP, so it checks this name rather than the address.
    #[envconfig(default = "")]
    pub worker_tls_server_name: String,

    /// `1` or `true` lets the router start without a call gate that checks
    /// callers. For local development only; 0 in every deployment. It has no
    /// effect on TLS.
    #[envconfig(default = "false")]
    pub connector_gateway_insecure_dev: Flag,
}

/// A boolean environment flag: `1`, `true` or `yes` is on, `0`, `false`,
/// `no` or empty is off.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Flag(pub bool);

impl FromStr for Flag {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_lowercase().as_str() {
            "1" | "true" | "yes" => Ok(Flag(true)),
            "0" | "false" | "no" | "" => Ok(Flag(false)),
            other => Err(format!("unknown flag value '{other}' (expected 1 or 0)")),
        }
    }
}

fn non_zero(secs: u64) -> Option<Duration> {
    (secs > 0).then(|| Duration::from_secs(secs))
}

impl Config {
    pub fn validate(&self) -> Result<(), String> {
        if self.max_request_bytes > contract::MAX_REQUEST_BYTES {
            return Err(format!(
                "MAX_REQUEST_BYTES must not be above the contract's {}",
                contract::MAX_REQUEST_BYTES
            ));
        }
        if self.max_response_bytes > contract::MAX_RESPONSE_BYTES {
            return Err(format!(
                "MAX_RESPONSE_BYTES must not be above the contract's {}",
                contract::MAX_RESPONSE_BYTES
            ));
        }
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
        if let Some(max) = self.max_deadline_ms {
            if max > contract::max_action_timeout().as_millis() as u64 {
                return Err(format!(
                    "MAX_DEADLINE_MS may only lower the contract's longest hard cap of {} ms",
                    contract::max_action_timeout().as_millis()
                ));
            }
        }
        let max_deadline_ms = self.max_deadline().as_millis() as u64;
        if self.default_deadline_ms > max_deadline_ms {
            return Err("DEFAULT_DEADLINE_MS must not be above MAX_DEADLINE_MS".to_string());
        }
        // A call admitted just before shutdown, or sent to a worker just
        // before it left the pool, must be able to run to its deadline.
        if max_deadline_ms > self.grpc_graceful_shutdown_secs * 1000 {
            return Err(
                "MAX_DEADLINE_MS must not be above GRPC_GRACEFUL_SHUTDOWN_SECS".to_string(),
            );
        }
        if max_deadline_ms > self.worker_drain_timeout_ms {
            return Err("MAX_DEADLINE_MS must not be above WORKER_DRAIN_TIMEOUT_MS".to_string());
        }
        if self.router_replicas == 0 {
            return Err("ROUTER_REPLICAS must be at least 1".to_string());
        }
        // Each replica enforces at least 1 for a positive cap, so a cap below
        // the replica count would admit more calls in the region than it says.
        let caps = std::iter::once((
            "TEAM_CONCURRENCY_CAP".to_string(),
            self.team_concurrency_cap,
        ))
        .chain(
            self.team_concurrency_overrides
                .0
                .iter()
                .map(|(team, cap)| (format!("the override of team {team}"), *cap)),
        );
        for (name, cap) in caps {
            if cap > 0 && cap < self.router_replicas {
                return Err(format!(
                    "{name} is {cap}, below ROUTER_REPLICAS ({}): use 0 or at least {}",
                    self.router_replicas, self.router_replicas
                ));
            }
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
            tls: None,
        }
    }

    pub fn router_settings(&self) -> RouterSettings {
        RouterSettings {
            deadline: DeadlinePolicy {
                default: Duration::from_millis(self.default_deadline_ms),
                max: self.max_deadline(),
                margin: Duration::from_millis(self.deadline_margin_ms),
            },
            max_request_bytes: self.max_request_bytes,
            max_response_bytes: self.max_response_bytes,
        }
    }

    /// The largest budget of a call: `MAX_DEADLINE_MS` when set, else the
    /// longest hard cap of the contract table.
    pub fn max_deadline(&self) -> Duration {
        match self.max_deadline_ms {
            Some(ms) => Duration::from_millis(ms),
            None => contract::max_action_timeout(),
        }
    }

    /// A warning for the startup log when `MAX_DEADLINE_MS` lowers the
    /// contract's longest hard cap, so some actions get less than their cap.
    pub fn max_deadline_warning(&self) -> Option<String> {
        let table = contract::max_action_timeout();
        (self.max_deadline() < table).then(|| {
            format!(
                "MAX_DEADLINE_MS is {} ms, below the contract's longest hard cap of {} ms; \
                 actions with a larger cap get less time",
                self.max_deadline().as_millis(),
                table.as_millis()
            )
        })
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

    fn config(pairs: &[(&str, &str)]) -> Result<Config, envconfig::Error> {
        let env: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        Config::init_from_hashmap(&env)
    }

    #[test]
    fn test_defaults_are_valid() {
        let c = config(&[]).unwrap();
        assert!(c.validate().is_ok());
        assert_eq!(c.worker_discovery_mode, DiscoveryMode::EndpointSlice);
        assert_eq!(c.health_probe_mode, ProbeMode::Auto);
        assert_eq!(c.health_probe_port, 8001);
        assert_eq!(c.health_probe_path, "/_readiness");
        assert_eq!(c.grpc_max_connection_age(), Some(Duration::from_secs(300)));
        assert_eq!(
            c.router_settings().max_request_bytes,
            contract::MAX_REQUEST_BYTES
        );
        assert_eq!(
            c.router_settings().max_response_bytes,
            contract::MAX_RESPONSE_BYTES
        );
        assert_eq!(c.team_limits().cap(1), 20);
    }

    #[test]
    fn test_max_deadline_comes_from_the_contract_table() {
        let table = contract::max_action_timeout();
        assert_eq!(table, Duration::from_secs(110));

        // Unset: the longest hard cap, so a 110 s action gets its full cap.
        let c = config(&[]).unwrap();
        assert!(c.validate().is_ok());
        assert_eq!(c.max_deadline(), table);
        assert_eq!(c.max_deadline_warning(), None);
        let longest = contract::ACTIONS
            .iter()
            .find(|spec| spec.max_timeout() == table)
            .unwrap();
        let mut metadata = tonic::metadata::MetadataMap::new();
        metadata.insert(crate::deadline::DEADLINE_HEADER, "200000".parse().unwrap());
        let policy = c.router_settings().deadline.for_action(longest);
        assert_eq!(policy.budget(&metadata).0, table, "{}", longest.name);

        // The variable may lower it, with a startup warning.
        let c = config(&[("MAX_DEADLINE_MS", "60000")]).unwrap();
        assert!(c.validate().is_ok());
        assert_eq!(c.max_deadline(), Duration::from_secs(60));
        assert!(c.max_deadline_warning().is_some());
        let policy = c.router_settings().deadline.for_action(longest);
        assert_eq!(policy.budget(&metadata).0, Duration::from_secs(60));

        let c = config(&[("MAX_DEADLINE_MS", "110000")]).unwrap();
        assert!(c.validate().is_ok());
        assert_eq!(c.max_deadline_warning(), None);
    }

    #[test]
    fn test_team_caps_are_divided_by_the_replicas() {
        let c = config(&[
            ("TEAM_CONCURRENCY_CAP", "100"),
            ("ROUTER_REPLICAS", "4"),
            ("TEAM_CONCURRENCY_OVERRIDES", "2:400,9:4,5:0"),
            ("CONNECTOR_GATEWAY_JWT_SECRETS", "test-key"),
        ])
        .unwrap();
        assert!(c.validate().is_ok());
        let limits = c.team_limits();
        assert_eq!(limits.cap(1), 25);
        assert_eq!(limits.cap(2), 100);
        assert_eq!(limits.cap(9), 1);
        assert_eq!(limits.cap(5), 0);
        assert_eq!(
            format!("{:?}", c.connector_gateway_jwt_secrets),
            "SigningKeys(1 keys)"
        );
    }

    #[test]
    fn test_validate_rejects() {
        let cases: [&[(&str, &str)]; 13] = [
            // Above the contract's longest hard cap.
            &[("MAX_DEADLINE_MS", "110001")],
            &[("MAX_REQUEST_BYTES", "1048577")],
            &[("MAX_RESPONSE_BYTES", "16777217")],
            &[("ROUTER_REPLICAS", "0")],
            &[("TEAM_CONCURRENCY_CAP", "2")],
            &[("TEAM_CONCURRENCY_OVERRIDES", "7:2")],
            &[("WORKER_DISCOVERY_MODE", "static")],
            &[("WORKER_DISCOVERY_MODE", "static"), ("WORKER_URLS", " , ")],
            &[("WORKER_SERVICE_NAME", "")],
            &[("DEFAULT_DEADLINE_MS", "120000")],
            &[("GRPC_GRACEFUL_SHUTDOWN_SECS", "80")],
            &[
                ("MAX_DEADLINE_MS", "100000"),
                ("WORKER_DRAIN_TIMEOUT_MS", "90000"),
            ],
            &[
                ("MAX_DEADLINE_MS", "110000"),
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
