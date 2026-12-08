// @hierarchy app

use std::sync::atomic::AtomicUsize;
use std::sync::Arc;

use axum::extract::State;
use axum::http::HeaderMap;
use axum::response::IntoResponse;
use axum::routing::get;
use axum::Router;
use futures::future::{ready, Ready};
use futures::StreamExt;

use ingestion_consumer::aperture;
use ingestion_consumer::batcher::worker_pool::WorkerPoolSource;
use ingestion_consumer::batcher::BatcherObserver;
use ingestion_consumer::debug_recorder::{
    BatcherLoad, DebugLoad, DebugRecorder, DebugState, GovernorLoad, RoutingDebug, WorkerStatus,
};
use ingestion_consumer::worker_registry::{WorkerId, WorkerRegistry};

#[derive(Clone)]
pub(crate) struct DebugApi {
    pub(crate) recorder: Arc<DebugRecorder>,
    pub(crate) registry: Arc<WorkerRegistry>,
    pub(crate) pool_source: WorkerPoolSource,
    pub(crate) observer: BatcherObserver,
    pub(crate) peer_tracker: Option<Arc<k8s_awareness::PeerTracker>>,
    pub(crate) group_id: String,
    /// Not empty: `main` mounts the routes only when a secret is set.
    pub(crate) secret: Arc<str>,
}

#[derive(Clone)]
struct EventsState {
    recorder: Arc<DebugRecorder>,
    secret: Arc<str>,
    active_subscribers: Arc<AtomicUsize>,
}

/// Every request must present the dedicated DEBUG_API_SECRET (the health
/// server binds broadly by default, so the routes must not be open to
/// anything that can reach the port).
pub(crate) fn routes(api: DebugApi) -> Router {
    let events_state = EventsState {
        recorder: Arc::clone(&api.recorder),
        secret: Arc::clone(&api.secret),
        active_subscribers: Arc::new(AtomicUsize::new(0)),
    };
    Router::new()
        .route("/debug/load", get(load))
        .route("/debug/state", get(state))
        .with_state(api)
        .merge(
            Router::new()
                .route("/debug/events", get(events))
                .with_state(events_state),
        )
}

async fn load(
    State(DebugApi {
        registry,
        pool_source,
        observer,
        peer_tracker,
        group_id,
        secret,
        ..
    }): State<DebugApi>,
    headers: HeaderMap,
) -> Result<axum::Json<DebugLoad>, axum::http::StatusCode> {
    if !debug_authorized(&headers, &secret) {
        return Err(axum::http::StatusCode::UNAUTHORIZED);
    }
    let load = build_debug_load(&group_id, &registry, &pool_source, &observer, &peer_tracker).await;
    Ok(axum::Json(load))
}

async fn state(
    State(DebugApi {
        recorder,
        registry,
        pool_source,
        observer,
        peer_tracker,
        group_id,
        secret,
    }): State<DebugApi>,
    headers: HeaderMap,
) -> Result<axum::Json<DebugState>, axum::http::StatusCode> {
    if !debug_authorized(&headers, &secret) {
        return Err(axum::http::StatusCode::UNAUTHORIZED);
    }
    let load = build_debug_load(&group_id, &registry, &pool_source, &observer, &peer_tracker).await;
    Ok(axum::Json(DebugState {
        group_id: load.group_id,
        workers: load.workers,
        batcher: load.batcher,
        peer_index: load.peer_index,
        peer_count: load.peer_count,
        routing: load.routing,
        events: recorder.backlog(),
    }))
}

fn events(
    State(EventsState {
        recorder,
        secret,
        active_subscribers,
    }): State<EventsState>,
    headers: HeaderMap,
) -> Ready<impl IntoResponse> {
    let response = if !debug_authorized(&headers, &secret) {
        Err(axum::http::StatusCode::UNAUTHORIZED)
    } else if active_subscribers.fetch_add(1, std::sync::atomic::Ordering::SeqCst)
        >= MAX_SSE_SUBSCRIBERS
    {
        active_subscribers.fetch_sub(1, std::sync::atomic::Ordering::SeqCst);
        Err(axum::http::StatusCode::TOO_MANY_REQUESTS)
    } else {
        // Decrements when the stream (and the closure owning the
        // guard) is dropped, covering client disconnects.
        let guard = SseSlotGuard(Arc::clone(&active_subscribers));
        // Subscribe BEFORE snapshotting the backlog so an event
        // recorded in between lands in the channel instead of
        // being missed; the seq filter below drops the overlap
        // (events present in both the backlog and the channel).
        let rx = recorder.subscribe();
        let backlog = recorder.backlog();
        let last_backlog_seq = backlog.last().map(|e| e.seq);
        let live = futures::stream::unfold(rx, |mut rx| async {
            loop {
                // A lagged subscriber skips dropped events
                // rather than dying.
                match rx.recv().await {
                    Ok(event) => return Some((event, rx)),
                    Err(tokio::sync::broadcast::error::RecvError::Lagged(_)) => continue,
                    Err(tokio::sync::broadcast::error::RecvError::Closed) => return None,
                }
            }
        })
        .filter(move |event| ready(last_backlog_seq.is_none_or(|seq| event.seq > seq)));
        let stream = futures::stream::iter(backlog)
            .chain(live)
            .map(move |event| {
                let _held = &guard;
                axum::response::sse::Event::default().json_data(&event)
            });
        Ok(axum::response::Sse::new(stream).keep_alive(axum::response::sse::KeepAlive::default()))
    };
    ready(response)
}

/// Maximum concurrent `/debug/events` SSE subscribers: each replays the
/// retained backlog and then holds a connection open, so an unbounded count
/// could pressure the shared health server.
const MAX_SSE_SUBSCRIBERS: usize = 8;

/// Releases an SSE subscriber slot when the stream is dropped.
struct SseSlotGuard(Arc<std::sync::atomic::AtomicUsize>);

impl Drop for SseSlotGuard {
    fn drop(&mut self) {
        self.0.fetch_sub(1, std::sync::atomic::Ordering::SeqCst);
    }
}

/// Whether the request carries the dedicated debug API secret. The secret is
/// never empty here (an empty secret disables the API entirely).
fn debug_authorized(headers: &axum::http::HeaderMap, secret: &str) -> bool {
    headers
        .get("x-debug-api-secret")
        .and_then(|value| value.to_str().ok())
        .is_some_and(|presented| constant_time_eq(presented, secret))
}

/// Compare without short-circuiting on the first mismatched byte, so response
/// timing doesn't leak how much of the secret matched.
fn constant_time_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

/// Merge the registry's health snapshots with the batcher's load into the
/// `/debug/load` payload.
async fn build_debug_load(
    group_id: &str,
    registry: &WorkerRegistry,
    pool_source: &WorkerPoolSource,
    observer: &BatcherObserver,
    peer_tracker: &Option<Arc<k8s_awareness::PeerTracker>>,
) -> DebugLoad {
    let (peer_index, peer_count) = match peer_tracker {
        Some(tracker) => {
            let peers = tracker.snapshot();
            (peers.self_index, Some(peers.peer_count()))
        }
        None => (None, None),
    };
    let batcher = observer.snapshot().await;
    // One registry pass feeds the worker rows AND the routing ring/slice, so a
    // worker joining or changing health mid-request can't make the payload
    // show slice badges that contradict the worker table.
    let snapshots = registry.health_snapshots();
    let ring = aperture::sorted_ring(
        snapshots
            .iter()
            .filter(|snap| !snap.draining)
            .map(|snap| WorkerId::from(snap.url.as_str()))
            .collect(),
    );
    let healthy: Vec<WorkerId> = snapshots
        .iter()
        .filter(|snap| snap.routable)
        .map(|snap| WorkerId::from(snap.url.as_str()))
        .collect();
    let slice = pool_source.slice(&ring, &healthy);
    let routing = RoutingDebug {
        strategy: pool_source.strategy().as_str().to_string(),
        min_aperture: pool_source.min_aperture(),
        ring: ring.iter().map(|w| w.to_string()).collect(),
        slice: slice.map(|s| s.iter().map(|c| c.worker.to_string()).collect()),
    };
    let workers = snapshots
        .into_iter()
        .map(|snap| {
            let (in_flight_requests, in_flight_messages) = batcher
                .per_worker
                .iter()
                .find(|load| load.worker.as_ref() == snap.url)
                .map_or((0, 0), |load| (load.requests, load.messages));
            WorkerStatus {
                url: snap.url,
                state: snap.state,
                draining: snap.draining,
                consecutive_probe_failures: snap.consecutive_probe_failures,
                passive_error_rate: snap.passive_error_rate,
                passive_samples: snap.passive_samples,
                in_flight_requests,
                in_flight_messages,
            }
        })
        .collect();
    DebugLoad {
        group_id: group_id.to_string(),
        workers,
        batcher: BatcherLoad {
            total_in_flight: batcher.in_flight_messages,
            pending_messages: batcher.pending_messages,
            in_flight_requests: batcher.in_flight_requests,
            keys: batcher.keys,
            queued_bytes: batcher.queued_bytes,
            waiting_keys: batcher.waiting_keys,
            claimed_keys: batcher.claimed_keys,
            governor: GovernorLoad {
                adaptation: batcher.governor.adaptation.as_str(),
                permits: batcher.governor.permits,
                ceiling: batcher.governor.ceiling,
                free_permits: batcher.governor.free_permits,
                starved_messages: batcher.governor.starved_messages,
                rtt_seconds: batcher.governor.rtt.map(|rtt| rtt.as_secs_f64()),
            },
        },
        peer_index,
        peer_count,
        routing,
    }
}
