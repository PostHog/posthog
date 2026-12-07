//! The workers the router can send to: one lazily connected Flight client per
//! worker, the in-flight count per worker, and the worker choice.

use std::num::NonZeroU64;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use common_worker_routing::{
    Candidate, Router, RoutingStrategy, WorkerId, WorkerLoad, WorkerRegistry,
};
use dashmap::DashMap;
use metrics::{counter, gauge};
use tonic::transport::{Channel, ClientTlsConfig, Endpoint};
use tracing::{info, warn};

use crate::metrics::{BACKEND_CALLS_TOTAL, BACKEND_IN_FLIGHT, READY_BACKENDS};
use crate::proto::flight_service_client::FlightServiceClient;

/// Framing and the action type on top of the body limits.
const MESSAGE_OVERHEAD_BYTES: usize = 64 * 1024;

/// How the router dials a worker.
#[derive(Clone, Debug)]
pub struct ChannelSettings {
    pub connect_timeout: Duration,
    pub keepalive_interval: Option<Duration>,
    pub keepalive_timeout: Duration,
    pub max_request_bytes: usize,
    pub max_response_bytes: usize,
    /// TLS to the workers. `None` dials them in plaintext.
    pub tls: Option<ClientTlsConfig>,
}

impl Default for ChannelSettings {
    fn default() -> Self {
        Self {
            connect_timeout: Duration::from_secs(1),
            keepalive_interval: None,
            keepalive_timeout: Duration::from_secs(10),
            max_request_bytes: 1024 * 1024,
            max_response_bytes: 16 * 1024 * 1024,
            tls: None,
        }
    }
}

const TCP_KEEPALIVE: Duration = Duration::from_secs(30);

/// The `https` URI of a worker for a TLS channel. Discovery names workers
/// `http://{ip}:{port}`, and tonic uses TLS only for an `https` URI, so any
/// other scheme would be dialled in plaintext: refuse it.
pub fn tls_uri(worker: &str) -> Result<String, String> {
    let (scheme, rest) = worker
        .split_once("://")
        .ok_or_else(|| format!("worker address {worker} has no scheme"))?;
    if scheme.eq_ignore_ascii_case("http") || scheme.eq_ignore_ascii_case("https") {
        Ok(format!("https://{rest}"))
    } else {
        Err(format!(
            "worker address {worker} must be http:// or https:// when worker TLS is on"
        ))
    }
}

/// One worker's client and its in-flight count.
pub struct Backend {
    worker: WorkerId,
    client: FlightServiceClient<Channel>,
    in_flight: AtomicUsize,
}

impl Backend {
    pub fn worker(&self) -> &WorkerId {
        &self.worker
    }

    /// A handle on the worker's channel. Cloning shares the connection.
    pub fn client(&self) -> FlightServiceClient<Channel> {
        self.client.clone()
    }

    pub fn in_flight(&self) -> usize {
        self.in_flight.load(Ordering::Acquire)
    }
}

/// The per-worker clients. Shared by the [`WorkerPool`] and the Flight health
/// probe, so both use one connection per worker.
pub struct Backends {
    by_worker: DashMap<WorkerId, Arc<Backend>>,
    settings: ChannelSettings,
}

impl Backends {
    pub fn new(settings: ChannelSettings) -> Self {
        Self {
            by_worker: DashMap::new(),
            settings,
        }
    }

    /// The worker's backend, created on first use. The channel connects on the
    /// first call. `None` when the worker id is not a valid URI.
    pub fn get_or_create(&self, worker: &WorkerId) -> Option<Arc<Backend>> {
        if let Some(backend) = self.by_worker.get(worker) {
            return Some(Arc::clone(&backend));
        }
        let channel = match self.endpoint(worker) {
            Ok(endpoint) => endpoint.connect_lazy(),
            Err(e) => {
                warn!(worker = %worker, error = %e, "invalid worker address");
                return None;
            }
        };
        let client = FlightServiceClient::new(channel)
            .max_encoding_message_size(self.settings.max_request_bytes + MESSAGE_OVERHEAD_BYTES)
            .max_decoding_message_size(self.settings.max_response_bytes + MESSAGE_OVERHEAD_BYTES);
        let backend = self
            .by_worker
            .entry(worker.clone())
            .or_insert_with(|| {
                Arc::new(Backend {
                    worker: worker.clone(),
                    client,
                    in_flight: AtomicUsize::new(0),
                })
            })
            .clone();
        Some(backend)
    }

    fn endpoint(&self, worker: &WorkerId) -> Result<Endpoint, String> {
        let s = &self.settings;
        let uri = match &s.tls {
            Some(_) => tls_uri(worker)?,
            None => worker.to_string(),
        };
        let mut endpoint = Endpoint::from_shared(uri)
            .map_err(|e| e.to_string())?
            .connect_timeout(s.connect_timeout)
            .tcp_nodelay(true)
            .tcp_keepalive(Some(TCP_KEEPALIVE));
        if let Some(interval) = s.keepalive_interval {
            endpoint = endpoint
                .http2_keep_alive_interval(interval)
                .keep_alive_timeout(s.keepalive_timeout)
                .keep_alive_while_idle(false);
        }
        if let Some(tls) = &s.tls {
            endpoint = endpoint
                .tls_config(tls.clone())
                .map_err(|e| e.to_string())?;
        }
        Ok(endpoint)
    }

    pub fn in_flight(&self, worker: &str) -> usize {
        self.by_worker.get(worker).map_or(0, |b| b.in_flight())
    }

    /// Drop the worker's client. Calls already holding it finish on it.
    pub fn remove(&self, worker: &str) {
        if self.by_worker.remove(worker).is_some() {
            gauge!(BACKEND_IN_FLIGHT, "worker" => Arc::<str>::from(worker)).set(0.0);
            info!(worker = %worker, "closed worker client");
        }
    }

    /// Workers that have a client.
    pub fn workers(&self) -> Vec<WorkerId> {
        self.by_worker.iter().map(|e| e.key().clone()).collect()
    }
}

/// A call's claim on a worker: counts as in flight until dropped.
pub struct Lease {
    backend: Arc<Backend>,
}

impl Lease {
    fn new(backend: Arc<Backend>) -> Self {
        let now = backend.in_flight.fetch_add(1, Ordering::AcqRel) + 1;
        gauge!(BACKEND_IN_FLIGHT, "worker" => backend.worker.clone()).set(now as f64);
        counter!(BACKEND_CALLS_TOTAL, "worker" => backend.worker.clone()).increment(1);
        Self { backend }
    }

    pub fn worker(&self) -> &WorkerId {
        &self.backend.worker
    }

    pub fn client(&self) -> FlightServiceClient<Channel> {
        self.backend.client()
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        let now = self.backend.in_flight.fetch_sub(1, Ordering::AcqRel) - 1;
        gauge!(BACKEND_IN_FLIGHT, "worker" => self.backend.worker.clone()).set(now as f64);
    }
}

/// The routable workers and the choice between them.
pub struct WorkerPool {
    registry: Arc<WorkerRegistry>,
    backends: Arc<Backends>,
    router: Mutex<Router>,
    slots: NonZeroU64,
}

impl WorkerPool {
    pub fn new(registry: Arc<WorkerRegistry>, backends: Arc<Backends>, slots: NonZeroU64) -> Self {
        Self::with_router(registry, backends, slots, Router::new(RoutingStrategy::P2c))
    }

    /// For tests: a router with a fixed seed.
    pub fn with_router(
        registry: Arc<WorkerRegistry>,
        backends: Arc<Backends>,
        slots: NonZeroU64,
        router: Router,
    ) -> Self {
        Self {
            registry,
            backends,
            router: Mutex::new(router),
            slots,
        }
    }

    pub fn registry(&self) -> &Arc<WorkerRegistry> {
        &self.registry
    }

    pub fn backends(&self) -> &Arc<Backends> {
        &self.backends
    }

    /// Workers that can take a call now: Healthy or Degraded, not draining.
    pub fn ready_count(&self) -> usize {
        self.registry.healthy_workers().len()
    }

    /// Readiness of the router: at least one worker can take a call.
    pub fn is_ready(&self) -> bool {
        let ready = self.ready_count();
        gauge!(READY_BACKENDS).set(ready as f64);
        ready > 0
    }

    /// Pick a worker for one call by weighted power-of-two-choices on in-flight
    /// calls per slot. `None` when no worker is routable.
    pub fn pick(&self) -> Option<Lease> {
        self.pick_excluding(&[])
    }

    /// [`WorkerPool::pick`], but never one of `tried`, so a retry goes to
    /// another worker. `None` when no other worker is routable.
    pub fn pick_excluding(&self, tried: &[WorkerId]) -> Option<Lease> {
        let mut healthy = self.registry.healthy_workers();
        healthy.retain(|w| !tried.contains(w));
        if healthy.is_empty() {
            return None;
        }
        let load: WorkerLoad = healthy
            .iter()
            .map(|w| (w.clone(), self.backends.in_flight(w)))
            .collect();
        let candidates: Vec<Candidate> = healthy
            .into_iter()
            .map(|w| Candidate::new(w, self.slots, NonZeroU64::MAX))
            .collect();
        let chosen = self
            .router
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .select(&candidates, &load)?;
        self.backends.get_or_create(&chosen).map(Lease::new)
    }

    /// One reaper pass: remove drained workers from the registry and close
    /// their clients, and close any client whose worker left the registry.
    /// `on_removed` runs for each removed worker. Run it about every second.
    pub fn reap(&self, mut on_removed: impl FnMut(&WorkerId)) {
        self.registry.reap_drained(
            |worker| self.backends.in_flight(worker) > 0,
            |worker| {
                self.backends.remove(worker);
                on_removed(worker);
            },
        );
        // A pick that raced the reaper can leave a client for a worker the
        // registry no longer has.
        let known: std::collections::HashSet<WorkerId> =
            self.registry.workers().into_iter().collect();
        for worker in self.backends.workers() {
            if !known.contains(&worker) && self.backends.in_flight(&worker) == 0 {
                self.backends.remove(&worker);
                on_removed(&worker);
            }
        }
        gauge!(READY_BACKENDS).set(self.ready_count() as f64);
    }
}
