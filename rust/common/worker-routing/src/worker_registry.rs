//! Worker health: active probes, passive outlier detection, and the
//! draining lifecycle of workers that leave the pool.

use std::collections::VecDeque;
use std::sync::Arc;
use std::time::{Duration, Instant};

use dashmap::mapref::entry::Entry;
use dashmap::DashMap;
use metrics::{counter, gauge, histogram};
use tokio_util::sync::CancellationToken;
use tracing::{info, warn};

use crate::metric_names::MetricNames;
use crate::probe::{HealthProbe, HttpReadyProbe};

const PASSIVE_WINDOW_MAX_ENTRIES: usize = 10_000;

/// Stable identity for a worker: its base HTTP URL (e.g. `http://10.0.0.1:9001`).
/// Used as the key for health, placement, and in-flight load so the worker
/// set can change at runtime without the index-shifting hazards of a `Vec`.
pub type WorkerId = Arc<str>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WorkerState {
    Healthy,
    Degraded,
    Unhealthy,
}

impl WorkerState {
    pub const ALL: [WorkerState; 3] = [
        WorkerState::Healthy,
        WorkerState::Degraded,
        WorkerState::Unhealthy,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            WorkerState::Healthy => "healthy",
            WorkerState::Degraded => "degraded",
            WorkerState::Unhealthy => "unhealthy",
        }
    }
}

/// Emit the worker health state as a state-set gauge: one series per state
/// labeled `state`, with the current state at 1 and all others at 0 (same
/// pattern as `kube_pod_status_phase`). Operators can alert on a state by
/// name without decoding magic numbers.
fn set_state_gauge(metrics: &MetricNames, worker_url: &str, current: WorkerState) {
    for state in WorkerState::ALL {
        gauge!(
            metrics.worker_health_state.clone(),
            "worker" => worker_url.to_string(),
            "state" => state.as_str(),
        )
        .set(if state == current { 1.0 } else { 0.0 });
    }
}

/// Clear the state-set gauge for a worker that has left the pool, so a departed
/// worker doesn't linger at 1 in dashboards.
fn clear_state_gauge(metrics: &MetricNames, worker_url: &str) {
    for state in WorkerState::ALL {
        gauge!(
            metrics.worker_health_state.clone(),
            "worker" => worker_url.to_string(),
            "state" => state.as_str(),
        )
        .set(0.0);
    }
}

/// Per-worker mutable health state.
struct WorkerHealth {
    state: WorkerState,
    state_entered_at: Instant,
    /// When the worker entered Unhealthy. None if the worker is not currently Unhealthy.
    unhealthy_since: Option<Instant>,
    consecutive_probe_failures: u32,
    /// Rolling window of passive send outcomes: (timestamp, is_error).
    /// Always appended in chronological order so the head is always the oldest entry.
    passive_window: VecDeque<(Instant, bool)>,
    /// The worker is draining: it left the pool (e.g. a deploy) but may still be
    /// finishing in-flight batches. It receives no new work and its `/_ready`
    /// probe failures are ignored (readiness is expected to be down), but send
    /// failures still escalate it (a crash mid-drain). It is reaped once
    /// `drain_deadline` passes — set to "now" when its in-flight reaches zero.
    drain_deadline: Option<Instant>,
}

impl WorkerHealth {
    fn new() -> Self {
        Self {
            state: WorkerState::Healthy,
            state_entered_at: Instant::now(),
            unhealthy_since: None,
            consecutive_probe_failures: 0,
            passive_window: VecDeque::new(),
            drain_deadline: None,
        }
    }

    fn is_draining(&self) -> bool {
        self.drain_deadline.is_some()
    }

    /// Whether this worker is currently eligible for routing: Healthy or
    /// Degraded, and not draining. The single definition behind both
    /// [`WorkerRegistry::healthy_workers`] and the debug snapshot.
    fn is_routable(&self) -> bool {
        !self.is_draining() && matches!(self.state, WorkerState::Healthy | WorkerState::Degraded)
    }

    /// Attempt a state transition. Returns true if the transition happened.
    ///
    /// Transitions to the same state are ignored. Transitions within
    /// `min_state_duration` of the last transition are blocked to prevent
    /// flapping.
    fn try_transition(
        &mut self,
        new_state: WorkerState,
        min_state_duration: Duration,
        worker_url: &str,
        metrics: &MetricNames,
        observer: &Option<Arc<dyn RegistryObserver>>,
    ) -> bool {
        if self.state == new_state {
            return false;
        }

        if self.state_entered_at.elapsed() < min_state_duration {
            return false;
        }

        let old_state = self.state;
        self.state = new_state;
        self.state_entered_at = Instant::now();
        // Reset so probe failure count is always scoped to the current state
        // epoch. Without this, a passive-driven transition (e.g. Healthy →
        // Degraded) carries the stale count into the new state, effectively
        // lowering the probe_failure_threshold by however many failures had
        // already accumulated.
        self.consecutive_probe_failures = 0;

        if new_state == WorkerState::Unhealthy && self.unhealthy_since.is_none() {
            self.unhealthy_since = Some(Instant::now());
        } else if new_state != WorkerState::Unhealthy {
            self.unhealthy_since = None;
        }

        info!(
            worker = %worker_url,
            from = old_state.as_str(),
            to = new_state.as_str(),
            "Worker state transition"
        );
        counter!(
            metrics.worker_state_transitions_total.clone(),
            "worker" => worker_url.to_string(),
            "from" => old_state.as_str(),
            "to" => new_state.as_str(),
        )
        .increment(1);
        set_state_gauge(metrics, worker_url, new_state);
        if let Some(observer) = observer {
            observer.worker_state_changed(worker_url, old_state, new_state);
        }

        true
    }

    fn is_dead(&self, dead_declaration: Duration) -> bool {
        self.state == WorkerState::Unhealthy
            && self
                .unhealthy_since
                .is_some_and(|t| t.elapsed() >= dead_declaration)
    }

    /// Prune passive window entries older than `window` and return
    /// `(error_rate, sample_count)` over the remaining entries.
    fn passive_error_rate(&mut self, window: Duration) -> (f64, usize) {
        let now = Instant::now();
        while let Some((t, _)) = self.passive_window.front() {
            if now.saturating_duration_since(*t) > window {
                self.passive_window.pop_front();
            } else {
                break;
            }
        }

        let total = self.passive_window.len();
        if total == 0 {
            return (0.0, 0);
        }

        let errors = self
            .passive_window
            .iter()
            .filter(|(_, is_err)| *is_err)
            .count();
        (errors as f64 / total as f64, total)
    }
}

/// Health and drain tuning for a [`WorkerRegistry`].
#[derive(Clone, Debug)]
pub struct HealthConfig {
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

/// Half the probe interval, so a round of probes ends before the next starts.
/// The floor keeps a very short interval from giving every probe a zero
/// deadline, which would mark the whole pool unhealthy.
fn probe_timeout(config: &HealthConfig) -> Duration {
    (config.probe_interval / 2).max(Duration::from_millis(1))
}

/// Everything a [`WorkerRegistry`] needs from the service that owns it.
pub struct RegistrySettings {
    pub health: HealthConfig,
    /// Names of the metrics the registry and discovery emit.
    pub metrics: MetricNames,
    /// The active health check run every `probe_interval`. `None` uses
    /// [`HttpReadyProbe`].
    pub probe: Option<Arc<dyn HealthProbe>>,
}

impl RegistrySettings {
    /// Settings with the HTTP `GET {worker}/_ready` probe. Every metric name
    /// starts with `metric_prefix`, for example `ingestion_consumer`.
    pub fn new(health: HealthConfig, metric_prefix: &str) -> Self {
        Self {
            health,
            metrics: MetricNames::with_prefix(metric_prefix),
            probe: None,
        }
    }

    /// Replace the active health check, for workers that don't serve
    /// `/_ready` over HTTP.
    pub fn with_probe(mut self, probe: Arc<dyn HealthProbe>) -> Self {
        self.probe = Some(probe);
        self
    }
}

/// A worker joining, draining, or leaving the pool.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MembershipChange {
    Add,
    Drain,
    Remove,
}

impl MembershipChange {
    pub fn as_str(self) -> &'static str {
        match self {
            MembershipChange::Add => "add",
            MembershipChange::Drain => "drain",
            MembershipChange::Remove => "remove",
        }
    }
}

/// Receives the registry's health and membership events, for example to
/// feed a debug UI. Called synchronously, sometimes while the registry holds
/// the worker's entry, so implementations must be cheap and must not call
/// back into the registry.
pub trait RegistryObserver: Send + Sync {
    fn worker_state_changed(&self, worker: &str, from: WorkerState, to: WorkerState);
    fn worker_membership_changed(&self, worker: &str, change: MembershipChange);
}

/// One worker's health as seen by the registry.
#[derive(Clone, Debug)]
pub struct WorkerHealthSnapshot {
    pub url: String,
    pub state: String,
    pub draining: bool,
    /// Eligible for routing right now (Healthy or Degraded, not draining).
    pub routable: bool,
    pub consecutive_probe_failures: u32,
    pub passive_error_rate: f64,
    pub passive_samples: usize,
}

/// Tracks the health state of each worker, keyed by worker URL so the
/// set can change at runtime (workers joining/leaving the pool). Uses two
/// independent signals:
///
/// - **Active probe**: the [`HealthProbe`] (by default GET `/_ready`) every
///   `probe_interval`. Two consecutive
///   failures move the worker to `Unhealthy`; one success starts the recovery
///   to `Degraded` (held for `degraded_hold`), then `Healthy`.
/// - **Passive signal**: rolling window of `send_batch` outcomes. If error rate
///   exceeds `passive_error_threshold` with at least `passive_min_samples`
///   samples, the worker moves one step toward `Unhealthy`. Only probe success
///   drives recovery.
///
/// All transitions respect a `min_state_duration` cooldown to prevent flapping.
///
/// A worker that has been `Unhealthy` for at least `dead_declaration` is
/// considered **dead**. A worker removed from the pool entirely is also
/// reported dead.
pub struct WorkerRegistry {
    workers: DashMap<WorkerId, WorkerHealth>,
    config: HealthConfig,
    metrics: MetricNames,
    probe: Arc<dyn HealthProbe>,
    observer: Option<Arc<dyn RegistryObserver>>,
}

impl WorkerRegistry {
    pub fn new(worker_urls: &[String], settings: impl Into<RegistrySettings>) -> Self {
        let RegistrySettings {
            health: config,
            metrics,
            probe,
        } = settings.into();
        let probe = probe.unwrap_or_else(|| Arc::new(HttpReadyProbe::new(probe_timeout(&config))));

        let workers = DashMap::new();
        for url in worker_urls {
            workers.insert(WorkerId::from(url.as_str()), WorkerHealth::new());
            // Emit the initial state so the gauge exists from startup rather
            // than only after the first transition.
            set_state_gauge(&metrics, url, WorkerState::Healthy);
        }

        Self {
            workers,
            config,
            metrics,
            probe,
            observer: None,
        }
    }

    /// Inject the health and membership event observer. Call before the
    /// registry is shared.
    pub fn set_observer(&mut self, observer: Arc<dyn RegistryObserver>) {
        self.observer = Some(observer);
    }

    pub fn metric_names(&self) -> &MetricNames {
        &self.metrics
    }

    /// Per-worker health snapshot, for example for a debug UI. Prunes each worker's
    /// passive window as a side effect (same as the metrics path).
    pub fn health_snapshots(&self) -> Vec<WorkerHealthSnapshot> {
        let passive_window = self.config.passive_window;
        self.workers
            .iter_mut()
            .map(|mut entry| {
                let url = entry.key().to_string();
                let health = entry.value_mut();
                let (passive_error_rate, passive_samples) =
                    health.passive_error_rate(passive_window);
                WorkerHealthSnapshot {
                    url,
                    state: health.state.as_str().to_string(),
                    draining: health.is_draining(),
                    routable: health.is_routable(),
                    consecutive_probe_failures: health.consecutive_probe_failures,
                    passive_error_rate,
                    passive_samples,
                }
            })
            .collect()
    }

    pub fn worker_count(&self) -> usize {
        self.workers.len()
    }

    /// Snapshot of all current worker ids.
    pub fn workers(&self) -> Vec<WorkerId> {
        self.workers.iter().map(|e| e.key().clone()).collect()
    }

    /// Snapshot of the workers that discovery lists, so not draining, in any
    /// health state. Every consumer of the same Service sees the same set.
    pub fn members(&self) -> Vec<WorkerId> {
        self.workers
            .iter()
            .filter(|e| !e.value().is_draining())
            .map(|e| e.key().clone())
            .collect()
    }

    /// Snapshot of worker ids currently eligible for routing: Healthy or
    /// Degraded, and not draining. Returned in arbitrary order.
    pub fn healthy_workers(&self) -> Vec<WorkerId> {
        self.workers
            .iter()
            .filter(|e| e.value().is_routable())
            .map(|e| e.key().clone())
            .collect()
    }

    /// Current state of a worker. An unknown worker (already removed from the
    /// pool) reports `Unhealthy` so callers never route to it.
    pub fn state(&self, worker: &str) -> WorkerState {
        self.workers
            .get(worker)
            .map(|h| h.state)
            .unwrap_or(WorkerState::Unhealthy)
    }

    /// Whether a worker is dead — Unhealthy for at least `dead_declaration`, or
    /// no longer in the pool at all.
    pub fn is_dead(&self, worker: &str) -> bool {
        self.workers
            .get(worker)
            .map(|h| h.is_dead(self.config.dead_declaration))
            .unwrap_or(true)
    }

    /// Add a worker to the pool. If it is already present and draining (it left
    /// and rejoined, e.g. a flapping EndpointSlice), clear the draining mark so
    /// it routes again; otherwise an existing worker keeps its current health.
    pub fn add_worker(&self, worker: WorkerId) {
        // `entry` makes the check-and-insert atomic — a plain `contains_key` +
        // `insert` could let a concurrent caller overwrite a fresh `WorkerHealth`
        // and reset health state.
        match self.workers.entry(worker.clone()) {
            Entry::Occupied(mut slot) => {
                // Already present. If it was draining (it left and rejoined, e.g.
                // a flapping EndpointSlice), clear the draining mark so it routes
                // again; otherwise it keeps its current health.
                if slot.get_mut().drain_deadline.take().is_some() {
                    info!(worker = %worker, "Draining worker rejoined the pool");
                }
            }
            Entry::Vacant(slot) => {
                set_state_gauge(&self.metrics, &worker, WorkerState::Healthy);
                info!(worker = %worker, "Worker added to pool");
                slot.insert(WorkerHealth::new());
                counter!(self.metrics.worker_membership_total.clone(), "action" => "add")
                    .increment(1);
                if let Some(observer) = &self.observer {
                    observer.worker_membership_changed(&worker, MembershipChange::Add);
                }
            }
        }
    }

    /// Mark a worker as draining: it stops receiving new work (excluded from
    /// `healthy_workers`) but is not treated as dead, so its already-sent
    /// in-flight batches finish and ACK normally. Probe failures are ignored
    /// while draining (its readiness is expected to be down), but send failures
    /// still escalate it (a crash mid-drain). The reaper removes it once
    /// `complete_drain` fires (in-flight reached zero) or `drain_timeout` elapses.
    pub fn start_draining(&self, worker: &str) {
        if let Some(mut health) = self.workers.get_mut(worker) {
            if health.is_draining() {
                return;
            }
            health.drain_deadline = Some(Instant::now() + self.config.drain_timeout);
            info!(worker = %worker, "Worker draining (no new work; finishing in-flight)");
            counter!(self.metrics.worker_membership_total.clone(), "action" => "drain")
                .increment(1);
            if let Some(observer) = &self.observer {
                observer.worker_membership_changed(worker, MembershipChange::Drain);
            }
        }
    }

    /// Mark a draining worker ready to reap now — called once its in-flight count
    /// reaches zero, so it's removed promptly instead of waiting for the timeout.
    pub fn complete_drain(&self, worker: &str) {
        if let Some(mut health) = self.workers.get_mut(worker) {
            if health.is_draining() {
                health.drain_deadline = Some(Instant::now());
            }
        }
    }

    pub fn is_draining(&self, worker: &str) -> bool {
        self.workers
            .get(worker)
            .map(|h| h.is_draining())
            .unwrap_or(false)
    }

    /// Draining workers whose reap deadline has passed (in-flight drained, or the
    /// timeout elapsed). The caller removes them from the registry and transport.
    pub fn reapable_workers(&self) -> Vec<WorkerId> {
        let now = Instant::now();
        self.workers
            .iter()
            .filter(|e| e.value().drain_deadline.is_some_and(|d| now >= d))
            .map(|e| e.key().clone())
            .collect()
    }

    /// All workers currently draining (regardless of deadline). The reaper uses
    /// this to complete the drain of a worker that left the pool while idle.
    pub fn draining_workers(&self) -> Vec<WorkerId> {
        self.workers
            .iter()
            .filter(|e| e.value().is_draining())
            .map(|e| e.key().clone())
            .collect()
    }

    /// One reaper pass over the draining workers. A draining worker with no
    /// in-flight work (per `has_in_flight`) completes its drain, since nothing
    /// is left to resolve it. Each worker whose reap deadline has passed is
    /// then removed, and `on_removed` runs right after its removal so the
    /// caller can drop its transport. `on_removed` runs outside every registry
    /// lock, so it may call back into the registry. Call this periodically.
    pub fn reap_drained(
        &self,
        has_in_flight: impl Fn(&WorkerId) -> bool,
        mut on_removed: impl FnMut(&WorkerId),
    ) {
        for worker in self.draining_workers() {
            if !has_in_flight(&worker) {
                self.complete_drain(&worker);
            }
        }
        for worker in self.reapable_workers() {
            // Check the deadline again under the entry lock: discovery can
            // re-admit the worker (clearing its deadline) after the snapshot.
            let now = Instant::now();
            let reaped = self
                .workers
                .remove_if(&worker, |_, health| {
                    health.drain_deadline.is_some_and(|d| now >= d)
                })
                .is_some();
            if reaped {
                self.record_removal(&worker);
                on_removed(&worker);
            }
        }
    }

    /// Remove a worker from the pool (e.g. it left the EndpointSlice).
    pub fn remove_worker(&self, worker: &str) {
        if self.workers.remove(worker).is_some() {
            self.record_removal(worker);
        }
    }

    fn record_removal(&self, worker: &str) {
        clear_state_gauge(&self.metrics, worker);
        info!(worker = %worker, "Worker removed from pool");
        counter!(self.metrics.worker_membership_total.clone(), "action" => "remove").increment(1);
        if let Some(observer) = &self.observer {
            observer.worker_membership_changed(worker, MembershipChange::Remove);
        }
    }

    /// Record the outcome of a `send_batch` call for the passive signal.
    pub fn record_outcome(&self, worker: &str, is_error: bool) {
        let Some(mut health) = self.workers.get_mut(worker) else {
            return;
        };

        health.passive_window.push_back((Instant::now(), is_error));
        if health.passive_window.len() > PASSIVE_WINDOW_MAX_ENTRIES {
            health.passive_window.pop_front();
        }

        let (error_rate, sample_count) = health.passive_error_rate(self.config.passive_window);
        gauge!(
            self.metrics.worker_passive_error_rate.clone(),
            "worker" => worker.to_string(),
        )
        .set(error_rate);

        if sample_count >= self.config.passive_min_samples
            && error_rate > self.config.passive_error_threshold
        {
            let target = match health.state {
                WorkerState::Healthy => Some(WorkerState::Degraded),
                WorkerState::Degraded => Some(WorkerState::Unhealthy),
                WorkerState::Unhealthy => None,
            };
            if let Some(new_state) = target {
                health.try_transition(
                    new_state,
                    self.config.min_state_duration,
                    worker,
                    &self.metrics,
                    &self.observer,
                );
            }
        }
    }

    /// Spawn a single background task that probes every current worker each
    /// `probe_interval`. Runs until `token` is cancelled. The worker set is
    /// re-read each tick, so workers added/removed at runtime are picked up.
    pub fn start_probing(self: Arc<Self>, token: CancellationToken) {
        tokio::spawn(async move {
            loop {
                tokio::select! {
                    _ = token.cancelled() => break,
                    _ = tokio::time::sleep(self.config.probe_interval) => {}
                }

                let workers = self.workers();
                let probes = workers.into_iter().map(|worker| {
                    let registry = Arc::clone(&self);
                    async move { registry.probe_once(&worker).await }
                });
                tokio::select! {
                    _ = token.cancelled() => break,
                    _ = futures::future::join_all(probes) => {}
                }
            }
        });
    }

    async fn probe_once(&self, worker: &str) {
        let start = Instant::now();
        // A probe that outlives the deadline counts as a failure, so one
        // stuck worker cannot hold up the whole round.
        let is_success =
            tokio::time::timeout(probe_timeout(&self.config), self.probe.probe(worker))
                .await
                .unwrap_or(false);
        let elapsed = start.elapsed();

        histogram!(
            self.metrics.worker_probe_duration_seconds.clone(),
            "worker" => worker.to_string(),
            "outcome" => if is_success { "success" } else { "failure" },
        )
        .record(elapsed.as_secs_f64());

        // The worker may have been removed between the snapshot and now.
        let Some(mut health) = self.workers.get_mut(worker) else {
            return;
        };

        // A draining worker's `/_ready` is expected to be down (it flipped
        // readiness to leave the pool), so ignore probe results — otherwise the
        // probe would march it to dead and evict its in-flight work. A crash
        // mid-drain is still caught by the passive send-failure signal.
        if health.is_draining() {
            return;
        }

        if is_success {
            health.consecutive_probe_failures = 0;

            let new_state = match health.state {
                WorkerState::Unhealthy => Some(WorkerState::Degraded),
                WorkerState::Degraded => {
                    if health.state_entered_at.elapsed() >= self.config.degraded_hold {
                        Some(WorkerState::Healthy)
                    } else {
                        None
                    }
                }
                WorkerState::Healthy => None,
            };
            if let Some(s) = new_state {
                health.try_transition(
                    s,
                    self.config.min_state_duration,
                    worker,
                    &self.metrics,
                    &self.observer,
                );
            }
        } else {
            health.consecutive_probe_failures += 1;
            warn!(
                worker = %worker,
                consecutive_failures = health.consecutive_probe_failures,
                "Worker probe failed"
            );
            if health.consecutive_probe_failures >= self.config.probe_failure_threshold {
                health.try_transition(
                    WorkerState::Unhealthy,
                    self.config.min_state_duration,
                    worker,
                    &self.metrics,
                    &self.observer,
                );
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;

    const W1: &str = "http://worker:9001";
    const W2: &str = "http://worker:9002";
    const W3: &str = "http://worker:9003";

    fn no_cooldown_config() -> HealthConfig {
        HealthConfig {
            probe_interval: Duration::from_millis(50),
            dead_declaration: Duration::from_millis(100),
            passive_window: Duration::from_millis(500),
            passive_error_threshold: 0.5,
            passive_min_samples: 3,
            degraded_hold: Duration::from_millis(50),
            min_state_duration: Duration::ZERO,
            probe_failure_threshold: 2,
            drain_timeout: Duration::from_secs(5),
        }
    }

    fn new_registry(urls: &[String], config: HealthConfig) -> WorkerRegistry {
        WorkerRegistry::new(urls, RegistrySettings::new(config, "test"))
    }

    fn one_worker() -> Vec<String> {
        vec![W1.to_string()]
    }

    fn three_workers() -> Vec<String> {
        vec![W1.to_string(), W2.to_string(), W3.to_string()]
    }

    // --- Passive signal transitions ---

    #[test]
    fn test_passive_healthy_to_degraded() {
        let registry = new_registry(&one_worker(), no_cooldown_config());

        // 3 errors = 100% error rate, 3 samples ≥ min_samples=3, rate > threshold=0.5
        registry.record_outcome(W1, true);
        registry.record_outcome(W1, true);
        registry.record_outcome(W1, true);

        assert_eq!(registry.state(W1), WorkerState::Degraded);
    }

    #[test]
    fn test_passive_degraded_to_unhealthy() {
        let registry = new_registry(&one_worker(), no_cooldown_config());

        for _ in 0..3 {
            registry.record_outcome(W1, true);
        }
        assert_eq!(registry.state(W1), WorkerState::Degraded);

        // One more error pushes Degraded → Unhealthy (still above threshold)
        registry.record_outcome(W1, true);
        assert_eq!(registry.state(W1), WorkerState::Unhealthy);
    }

    #[test]
    fn test_passive_below_threshold_stays_healthy() {
        let registry = new_registry(&one_worker(), no_cooldown_config());

        // 1 error out of 3 = 33% < threshold=50%
        registry.record_outcome(W1, true);
        registry.record_outcome(W1, false);
        registry.record_outcome(W1, false);

        assert_eq!(registry.state(W1), WorkerState::Healthy);
    }

    #[test]
    fn test_passive_below_min_samples_stays_healthy() {
        let registry = new_registry(&one_worker(), no_cooldown_config());

        // 2 errors but only 2 samples < min_samples=3
        registry.record_outcome(W1, true);
        registry.record_outcome(W1, true);

        assert_eq!(registry.state(W1), WorkerState::Healthy);
    }

    #[test]
    fn test_passive_unhealthy_stays_unhealthy() {
        let registry = new_registry(&one_worker(), no_cooldown_config());

        for _ in 0..4 {
            registry.record_outcome(W1, true);
        }
        assert_eq!(registry.state(W1), WorkerState::Unhealthy);

        registry.record_outcome(W1, true);
        assert_eq!(registry.state(W1), WorkerState::Unhealthy);
    }

    // --- Cooldown ---

    #[test]
    fn test_cooldown_blocks_transition() {
        let config = HealthConfig {
            min_state_duration: Duration::from_secs(100),
            ..no_cooldown_config()
        };
        let registry = new_registry(&one_worker(), config);

        registry.record_outcome(W1, true);
        registry.record_outcome(W1, true);
        registry.record_outcome(W1, true);

        assert_eq!(registry.state(W1), WorkerState::Healthy);
    }

    // --- Probe-driven transitions (via direct WorkerHealth manipulation) ---

    #[test]
    fn test_probe_failures_to_unhealthy() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        let mut health = registry.workers.get_mut(W1).unwrap();

        health.consecutive_probe_failures = 2;
        let transitioned = health.try_transition(
            WorkerState::Unhealthy,
            Duration::ZERO,
            W1,
            &registry.metrics,
            &None,
        );

        assert!(transitioned);
        assert_eq!(health.state, WorkerState::Unhealthy);
        assert!(health.unhealthy_since.is_some());
    }

    #[test]
    fn test_probe_success_unhealthy_to_degraded() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        let mut health = registry.workers.get_mut(W1).unwrap();

        health.try_transition(
            WorkerState::Unhealthy,
            Duration::ZERO,
            W1,
            &registry.metrics,
            &None,
        );
        assert_eq!(health.state, WorkerState::Unhealthy);

        let transitioned = health.try_transition(
            WorkerState::Degraded,
            Duration::ZERO,
            W1,
            &registry.metrics,
            &None,
        );

        assert!(transitioned);
        assert_eq!(health.state, WorkerState::Degraded);
        assert!(health.unhealthy_since.is_none());
    }

    #[test]
    fn test_probe_failure_threshold_not_reached() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        let health = registry.workers.get(W1).unwrap();

        assert_eq!(health.state, WorkerState::Healthy);
    }

    // --- Dead declaration ---

    #[tokio::test]
    async fn test_dead_declaration_fires_after_duration() {
        let config = HealthConfig {
            dead_declaration: Duration::from_millis(30),
            ..no_cooldown_config()
        };
        let registry = new_registry(&one_worker(), config);

        for _ in 0..4 {
            registry.record_outcome(W1, true);
        }
        assert_eq!(registry.state(W1), WorkerState::Unhealthy);
        assert!(!registry.is_dead(W1));

        tokio::time::sleep(Duration::from_millis(40)).await;
        assert!(registry.is_dead(W1));
    }

    #[test]
    fn test_healthy_worker_is_not_dead() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        assert!(!registry.is_dead(W1));
    }

    // --- Membership ---

    #[test]
    fn test_unknown_worker_is_dead_and_unhealthy() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        assert!(registry.is_dead("http://worker:9999"));
        assert_eq!(registry.state("http://worker:9999"), WorkerState::Unhealthy);
    }

    #[test]
    fn test_add_worker_makes_it_healthy_and_routable() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        assert_eq!(registry.worker_count(), 1);

        registry.add_worker(WorkerId::from(W2));
        assert_eq!(registry.worker_count(), 2);
        assert_eq!(registry.state(W2), WorkerState::Healthy);
        assert!(registry.healthy_workers().iter().any(|w| w.as_ref() == W2));
    }

    #[test]
    fn test_add_worker_is_idempotent_and_preserves_state() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        // Drive W1 to Degraded, then re-add it — must not reset to Healthy.
        for _ in 0..3 {
            registry.record_outcome(W1, true);
        }
        assert_eq!(registry.state(W1), WorkerState::Degraded);

        registry.add_worker(WorkerId::from(W1));
        assert_eq!(registry.worker_count(), 1);
        assert_eq!(registry.state(W1), WorkerState::Degraded);
    }

    #[test]
    fn test_remove_worker_drops_it_from_pool() {
        let registry = new_registry(&three_workers(), no_cooldown_config());
        registry.remove_worker(W2);

        assert_eq!(registry.worker_count(), 2);
        assert!(registry.is_dead(W2));
        assert!(!registry.healthy_workers().iter().any(|w| w.as_ref() == W2));
    }

    #[test]
    fn test_healthy_workers_excludes_unhealthy() {
        let registry = new_registry(&three_workers(), no_cooldown_config());
        for _ in 0..4 {
            registry.record_outcome(W2, true);
        }
        assert_eq!(registry.state(W2), WorkerState::Unhealthy);

        let healthy = registry.healthy_workers();
        assert_eq!(healthy.len(), 2);
        assert!(!healthy.iter().any(|w| w.as_ref() == W2));
    }

    #[test]
    fn test_members_keep_unhealthy_workers_and_drop_draining_ones() {
        let registry = new_registry(&three_workers(), no_cooldown_config());
        for _ in 0..4 {
            registry.record_outcome(W2, true);
        }
        registry.start_draining(W3);

        let mut members: Vec<String> = registry.members().iter().map(|w| w.to_string()).collect();
        members.sort();
        assert_eq!(members, vec![W1.to_string(), W2.to_string()]);
    }

    // --- Draining lifecycle ---

    #[test]
    fn test_draining_excludes_from_routing_but_not_dead() {
        let registry = new_registry(&three_workers(), no_cooldown_config());
        registry.start_draining(W2);

        assert!(registry.is_draining(W2));
        assert!(
            !registry.is_dead(W2),
            "a draining worker is alive, not dead"
        );
        assert_eq!(
            registry.state(W2),
            WorkerState::Healthy,
            "draining doesn't change the health state"
        );
        assert!(
            !registry.healthy_workers().iter().any(|w| w.as_ref() == W2),
            "a draining worker is not routable"
        );
        assert_eq!(registry.worker_count(), 3, "still in the pool until reaped");
    }

    #[test]
    fn test_complete_drain_makes_reapable() {
        // Long timeout, so only complete_drain (in-flight reached zero) reaps it.
        let config = HealthConfig {
            drain_timeout: Duration::from_secs(3600),
            ..no_cooldown_config()
        };
        let registry = new_registry(&three_workers(), config);
        registry.start_draining(W2);
        assert!(
            registry.reapable_workers().is_empty(),
            "not reapable until drained or timed out"
        );

        registry.complete_drain(W2);
        assert_eq!(registry.reapable_workers(), vec![WorkerId::from(W2)]);
    }

    #[tokio::test]
    async fn test_drain_timeout_makes_reapable() {
        let config = HealthConfig {
            drain_timeout: Duration::from_millis(20),
            ..no_cooldown_config()
        };
        let registry = new_registry(&one_worker(), config);
        registry.start_draining(W1);
        assert!(registry.reapable_workers().is_empty());

        tokio::time::sleep(Duration::from_millis(30)).await;
        assert_eq!(registry.reapable_workers(), vec![WorkerId::from(W1)]);
    }

    #[test]
    fn test_add_worker_rejoin_clears_draining() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        registry.start_draining(W1);
        assert!(registry.is_draining(W1));

        registry.add_worker(WorkerId::from(W1));
        assert!(!registry.is_draining(W1), "rejoining clears draining");
        assert!(registry.healthy_workers().iter().any(|w| w.as_ref() == W1));
    }

    #[test]
    fn test_start_draining_unknown_worker_is_noop() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        registry.start_draining("http://worker:9999");
        assert!(!registry.is_draining("http://worker:9999"));
        assert!(registry.reapable_workers().is_empty());
    }

    // --- Passive window pruning ---

    #[tokio::test]
    async fn test_passive_window_prunes_old_entries() {
        let config = HealthConfig {
            passive_window: Duration::from_millis(30),
            passive_min_samples: 2,
            passive_error_threshold: 0.5,
            ..no_cooldown_config()
        };
        let registry = new_registry(&one_worker(), config);

        registry.record_outcome(W1, true);
        registry.record_outcome(W1, true);
        assert_eq!(registry.state(W1), WorkerState::Degraded);

        tokio::time::sleep(Duration::from_millis(40)).await;
        registry.record_outcome(W1, false);
        registry.record_outcome(W1, false);

        let (rate, count) = {
            let mut health = registry.workers.get_mut(W1).unwrap();
            health.passive_error_rate(Duration::from_millis(30))
        };

        assert_eq!(count, 2);
        assert_eq!(rate, 0.0);
    }

    // --- Multiple workers ---

    #[test]
    fn test_worker_count() {
        let registry = new_registry(&three_workers(), no_cooldown_config());
        assert_eq!(registry.worker_count(), 3);
    }

    #[test]
    fn test_states_are_independent_per_worker() {
        let registry = new_registry(&three_workers(), no_cooldown_config());

        for _ in 0..4 {
            registry.record_outcome(W2, true);
        }

        assert_eq!(registry.state(W1), WorkerState::Healthy);
        assert_eq!(registry.state(W2), WorkerState::Unhealthy);
        assert_eq!(registry.state(W3), WorkerState::Healthy);
    }

    #[tokio::test]
    async fn test_is_dead_is_per_worker() {
        let config = HealthConfig {
            dead_declaration: Duration::from_millis(30),
            ..no_cooldown_config()
        };
        let registry = new_registry(&three_workers(), config);

        for _ in 0..4 {
            registry.record_outcome(W3, true);
        }

        tokio::time::sleep(Duration::from_millis(40)).await;

        assert!(!registry.is_dead(W1));
        assert!(!registry.is_dead(W2));
        assert!(registry.is_dead(W3));
    }

    // --- consecutive_probe_failures reset on transition ---

    #[test]
    fn test_probe_failure_count_reset_on_passive_transition() {
        let registry = new_registry(&one_worker(), no_cooldown_config());

        registry
            .workers
            .get_mut(W1)
            .unwrap()
            .consecutive_probe_failures = 1;

        registry.record_outcome(W1, true);
        registry.record_outcome(W1, true);
        registry.record_outcome(W1, true);
        assert_eq!(registry.state(W1), WorkerState::Degraded);

        assert_eq!(
            registry.workers.get(W1).unwrap().consecutive_probe_failures,
            0,
            "try_transition must reset consecutive_probe_failures so the Degraded epoch needs a full probe_failure_threshold failures to reach Unhealthy"
        );
    }

    // --- passive_window size cap ---

    #[test]
    fn test_passive_window_capped_at_max_entries() {
        let registry = new_registry(&one_worker(), no_cooldown_config());

        for _ in 0..PASSIVE_WINDOW_MAX_ENTRIES + 10 {
            registry.record_outcome(W1, false);
        }

        assert!(
            registry.workers.get(W1).unwrap().passive_window.len() <= PASSIVE_WINDOW_MAX_ENTRIES,
            "passive_window must not exceed PASSIVE_WINDOW_MAX_ENTRIES"
        );
    }

    // --- Same-state no-op ---

    #[test]
    fn test_transition_to_same_state_is_noop() {
        let registry = new_registry(&one_worker(), no_cooldown_config());
        let mut health = registry.workers.get_mut(W1).unwrap();

        let transitioned = health.try_transition(
            WorkerState::Healthy,
            Duration::ZERO,
            W1,
            &registry.metrics,
            &None,
        );

        assert!(!transitioned);
        assert_eq!(health.state, WorkerState::Healthy);
    }

    // --- Service seams: metric prefix, probe, reaper, observer ---

    #[test]
    fn test_metrics_are_named_with_the_caller_prefix() {
        let recorder = metrics_util::debugging::DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        metrics::with_local_recorder(&recorder, || {
            let registry = WorkerRegistry::new(
                &one_worker(),
                RegistrySettings::new(no_cooldown_config(), "svc"),
            );
            for _ in 0..3 {
                registry.record_outcome(W1, true);
            }
            crate::discovery::reconcile_membership(
                &registry,
                &std::collections::HashSet::from([WorkerId::from(W2)]),
            );
            registry.remove_worker(W1);
        });

        let mut names: Vec<String> = snapshotter
            .snapshot()
            .into_vec()
            .into_iter()
            .map(|(key, ..)| key.key().name().to_string())
            .collect();
        names.sort();
        names.dedup();
        assert_eq!(
            names,
            vec![
                "svc_discovery_workers",
                "svc_worker_health_state",
                "svc_worker_membership_total",
                "svc_worker_passive_error_rate",
                "svc_worker_state_transitions_total",
            ]
        );
    }

    /// Hangs until `ready` is set, then answers ready.
    struct FakeProbe {
        ready: std::sync::atomic::AtomicBool,
    }

    impl HealthProbe for FakeProbe {
        fn probe<'a>(&'a self, _worker: &'a str) -> futures::future::BoxFuture<'a, bool> {
            if self.ready.load(std::sync::atomic::Ordering::SeqCst) {
                Box::pin(async { true })
            } else {
                Box::pin(futures::future::pending())
            }
        }
    }

    #[tokio::test(start_paused = true)]
    async fn test_a_custom_probe_drives_health_and_a_hung_probe_counts_as_a_failure() {
        let recorder = metrics_util::debugging::DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let probe = Arc::new(FakeProbe {
            ready: std::sync::atomic::AtomicBool::new(false),
        });
        let registry = Arc::new(WorkerRegistry::new(
            &one_worker(),
            RegistrySettings::new(no_cooldown_config(), "test").with_probe(probe.clone()),
        ));
        let token = CancellationToken::new();
        Arc::clone(&registry).start_probing(token.clone());

        // probe_interval 50ms (deadline 25ms), probe_failure_threshold 2.
        tokio::time::sleep(Duration::from_millis(160)).await;
        assert_eq!(registry.state(W1), WorkerState::Unhealthy);

        probe.ready.store(true, std::sync::atomic::Ordering::SeqCst);
        tokio::time::sleep(Duration::from_millis(80)).await;
        assert_eq!(registry.state(W1), WorkerState::Degraded);
        token.cancel();

        assert!(snapshotter
            .snapshot()
            .into_vec()
            .iter()
            .any(|(key, ..)| key.key().name() == "test_worker_probe_duration_seconds"));
    }

    /// Never answers. Sets `started` when polled and `dropped` when the
    /// registry drops the probe future.
    #[derive(Default)]
    struct StuckProbe {
        started: Arc<std::sync::atomic::AtomicBool>,
        dropped: Arc<std::sync::atomic::AtomicBool>,
    }

    struct SetOnDrop(Arc<std::sync::atomic::AtomicBool>);

    impl Drop for SetOnDrop {
        fn drop(&mut self) {
            self.0.store(true, std::sync::atomic::Ordering::SeqCst);
        }
    }

    impl HealthProbe for StuckProbe {
        fn probe<'a>(&'a self, _worker: &'a str) -> futures::future::BoxFuture<'a, bool> {
            self.started
                .store(true, std::sync::atomic::Ordering::SeqCst);
            let guard = SetOnDrop(Arc::clone(&self.dropped));
            Box::pin(async move {
                let _guard = guard;
                futures::future::pending::<bool>().await
            })
        }
    }

    #[tokio::test(start_paused = true)]
    async fn test_cancel_stops_a_probe_round_before_its_deadline() {
        let probe = Arc::new(StuckProbe::default());
        let registry = Arc::new(WorkerRegistry::new(
            &one_worker(),
            RegistrySettings::new(no_cooldown_config(), "test").with_probe(probe.clone()),
        ));
        let token = CancellationToken::new();
        Arc::clone(&registry).start_probing(token.clone());

        // The first round starts at 50ms; its probe deadline is at 75ms.
        tokio::time::sleep(Duration::from_millis(55)).await;
        assert!(probe.started.load(std::sync::atomic::Ordering::SeqCst));
        assert!(!probe.dropped.load(std::sync::atomic::Ordering::SeqCst));

        token.cancel();
        tokio::time::sleep(Duration::from_millis(1)).await;
        assert!(
            probe.dropped.load(std::sync::atomic::Ordering::SeqCst),
            "cancel must drop the in-flight probe without waiting for its deadline"
        );
    }

    #[test]
    fn test_probe_timeout_is_half_the_interval_and_never_zero() {
        for (interval_ms, timeout_ms) in [(50, 25), (2, 1), (1, 1), (0, 1)] {
            let config = HealthConfig {
                probe_interval: Duration::from_millis(interval_ms),
                ..no_cooldown_config()
            };
            assert_eq!(
                probe_timeout(&config),
                Duration::from_millis(timeout_ms),
                "interval {interval_ms}ms"
            );
        }
    }

    #[test]
    fn test_reap_drained_removes_idle_draining_workers_and_keeps_busy_ones() {
        let config = HealthConfig {
            drain_timeout: Duration::from_secs(3600),
            ..no_cooldown_config()
        };
        let registry = new_registry(&three_workers(), config);
        registry.start_draining(W1);
        registry.start_draining(W2);

        let mut removed = Vec::new();
        registry.reap_drained(
            |worker| worker.as_ref() == W2,
            |worker| removed.push(worker.clone()),
        );

        assert_eq!(removed, vec![WorkerId::from(W1)]);
        let mut left: Vec<String> = registry.workers().iter().map(|w| w.to_string()).collect();
        left.sort();
        assert_eq!(left, vec![W2.to_string(), W3.to_string()]);
        assert!(registry.is_draining(W2), "a busy worker keeps draining");
    }

    #[test]
    fn test_reap_drained_keeps_a_worker_that_rejoined_after_the_snapshot() {
        let registry = new_registry(&three_workers(), no_cooldown_config());
        registry.start_draining(W1);
        registry.start_draining(W2);
        registry.complete_drain(W1);
        registry.complete_drain(W2);

        // Both are reapable when the reaper takes its snapshot. Discovery
        // re-admits the second one while the reaper removes the first.
        let mut removed: Vec<WorkerId> = Vec::new();
        registry.reap_drained(
            |_| false,
            |worker| {
                if removed.is_empty() {
                    let other = if worker.as_ref() == W1 { W2 } else { W1 };
                    registry.add_worker(WorkerId::from(other));
                }
                removed.push(worker.clone());
            },
        );

        assert_eq!(removed.len(), 1, "{removed:?}");
        let rejoined = if removed[0].as_ref() == W1 { W2 } else { W1 };
        assert!(registry
            .healthy_workers()
            .iter()
            .any(|w| w.as_ref() == rejoined));
        assert_eq!(registry.worker_count(), 2);
    }

    #[derive(Default)]
    struct EventLog(std::sync::Mutex<Vec<String>>);

    impl RegistryObserver for EventLog {
        fn worker_state_changed(&self, worker: &str, from: WorkerState, to: WorkerState) {
            self.0
                .lock()
                .unwrap()
                .push(format!("{worker} {} -> {}", from.as_str(), to.as_str()));
        }

        fn worker_membership_changed(&self, worker: &str, change: MembershipChange) {
            self.0
                .lock()
                .unwrap()
                .push(format!("{worker} {}", change.as_str()));
        }
    }

    #[test]
    fn test_observer_receives_health_and_membership_events() {
        let log = Arc::new(EventLog::default());
        let mut registry = new_registry(&one_worker(), no_cooldown_config());
        registry.set_observer(log.clone());

        for _ in 0..3 {
            registry.record_outcome(W1, true);
        }
        registry.add_worker(WorkerId::from(W2));
        registry.start_draining(W2);
        registry.remove_worker(W2);

        assert_eq!(
            *log.0.lock().unwrap(),
            vec![
                format!("{W1} healthy -> degraded"),
                format!("{W2} add"),
                format!("{W2} drain"),
                format!("{W2} remove"),
            ]
        );
    }
}
