use std::future::ready;
use std::sync::Arc;
use std::time::Duration;

use axum::body::Body;
use axum::extract::DefaultBodyLimit;
use axum::http::{header, HeaderValue, Method, Request, StatusCode};
use axum::middleware::Next;
use axum::response::Response;
use axum::Extension;
use axum::{
    routing::{get, post},
    Router,
};
use chrono::{DateTime, Duration as ChronoDuration, Utc};
use lifecycle::{LivenessHandler, ReadinessHandler};
use tower::limit::ConcurrencyLimitLayer;
use tower_http::cors::{AllowHeaders, AllowOrigin, CorsLayer};
use tower_http::sensitive_headers::SetSensitiveRequestHeadersLayer;
use tower_http::trace::TraceLayer;

use crate::event_restrictions::EventRestrictionService;
use crate::global_rate_limiter::GlobalRateLimiter;
use crate::otel;
use crate::outputs::OutputRegistry;
use crate::test_endpoint;
use crate::v0_request::DataType;
use crate::{ai_endpoint, time::TimeSource, v0_endpoint};
use common_ingestion_warnings::WarningEmitter;
use common_redis::Client;
use limiters::overflow::OverflowLimiter;
use limiters::redis::RedisLimiter;
use limiters::token_dropper::TokenDropper;

use crate::ai_event_limits::AI_MAX_EVENT_BYTES_CEILING;
use crate::ai_event_size_caps::AiEventSizeCaps;
use crate::config::CaptureMode;
use crate::metrics_middleware::track_metrics;
use crate::quota_limiters::CaptureQuotaLimiter;
use metrics_exporter_prometheus::PrometheusHandle;

/// Wire-body ceiling for every v0 analytics route. One handler serves `/e`,
/// `/batch`, `/capture`, `/track` and `/engage`, and a batch is accepted on any
/// of them, so the cap is a property of the pipeline rather than of the path.
pub const BATCH_BODY_SIZE: usize = 20 * 1024 * 1024; // 20MB

const RECORDING_BODY_SIZE: usize = 25 * 1024 * 1024; // 25MB

/// One event at the shared ceiling, plus the 10% multipart allows for framing.
pub const AI_BODY_SIZE: usize =
    (AI_MAX_EVENT_BYTES_CEILING + AI_MAX_EVENT_BYTES_CEILING / 10) as usize;

/// A route group's wire-body ceiling, carried as a request extension.
///
/// `DefaultBodyLimit` only inserts an extension that `Bytes`-style extractors
/// read. Handlers that stream take `Body`, which never reads it, so they would
/// otherwise fall back to the much larger decompressed budget. Both layers are
/// applied from the same constant so one number governs the route either way.
#[derive(Debug, Clone, Copy)]
pub struct WireBodyLimit(pub usize);

#[derive(Clone)]
pub struct State {
    pub outputs: Arc<OutputRegistry>,
    pub timesource: Arc<dyn TimeSource + Send + Sync>,
    pub redis: Arc<dyn Client + Send + Sync>,
    pub global_rate_limiter_token_distinctid: Option<Arc<GlobalRateLimiter>>,
    pub quota_limiter: Arc<CaptureQuotaLimiter>,
    pub token_dropper: Arc<TokenDropper>,
    /// Restriction service scoped to all pipelines this capture deployment
    /// produces to (e.g. `[Analytics, ErrorTracking]` for the events
    /// deployment). Callers select the pipeline per event when looking up
    /// restrictions — see `events::analytics::process_events`.
    pub event_restriction_service: Option<EventRestrictionService>,
    pub event_payload_size_limit: usize,
    pub historical_cfg: HistoricalConfig,
    pub is_mirror_deploy: bool,
    pub verbose_sample_percent: f32,
    pub ai_max_sum_of_parts_bytes: usize,
    /// Largest AI-lane event each token may send (`AI_MAX_EVENT_BYTES`, raised
    /// per token by `AI_MAX_EVENT_BYTES_OVERRIDES_CSV`). `0` disables the ceiling.
    pub ai_max_event_bytes: AiEventSizeCaps,
    pub body_chunk_read_timeout: Option<Duration>,
    pub body_read_chunk_size_kb: usize,
    pub capture_v1_max_compressed_body_bytes: usize,
    pub capture_v1_max_decompressed_body_bytes: usize,
    /// In-process overflow limiter (governor-backed) for `DataType::AnalyticsMain`
    /// events. When present, every handler that emits analytics events runs
    /// the shared `events::overflow_stamping::stamp_overflow_reason` helper,
    /// which calls `is_limited` per event and stamps
    /// `ProcessedEventMetadata::overflow_reason` with `ForceLimited` or
    /// `RateLimited { .. }` so the kafka sink can route to the overflow topic.
    /// Call sites that consult this limiter:
    /// * `events::analytics::process_events` (analytics batch path)
    /// * `ai_endpoint::ai_handler` (`/i/v0/ai`)
    /// * `otel::otel_handler` (`/i/v0/ai/otel`)
    ///
    /// This lives in `State` (not in the sink) so routing policy sits in the
    /// pipeline alongside every other routing decision, and so the sink stays
    /// a pure mechanism layer with cheap Arc-based clones.
    pub overflow_limiter: Option<Arc<OverflowLimiter>>,
    /// Dedicated overflow limiter for the AI lane (`DataType::AiEvents` /
    /// `Destination::AiMain`). Same knobs as `overflow_limiter` but a
    /// separate governor instance, so per-key budgets are isolated: analytics
    /// volume never pushes a key's AI events into AI overflow and AI volume
    /// never burns the analytics budget. Only built when both
    /// `OVERFLOW_ENABLED` and `AI_EVENTS_OVERFLOW_ENABLED` are set; `None` leaves
    /// only restriction overflow, which reaches AI overflow on every deployment
    /// with that lane (not Import).
    pub ai_events_overflow_limiter: Option<Arc<OverflowLimiter>>,
    /// AI-lane per-token byte budget; `None` when disabled. A second instance
    /// of the same global rate limiter the `token:distinct_id` field holds,
    /// charged an event's serialized size rather than `1`. Drops over-budget
    /// events, unlike the overflow limiter's reroute.
    pub ai_byte_rate_limiter: Option<Arc<GlobalRateLimiter>>,
    /// Redis-backed replay overflow limiter for session recording sessions.
    /// When present, the recordings pipeline calls `is_limited(session_id)`
    /// and stamps `ProcessedEventMetadata::overflow_reason = ReplayLimited` so
    /// the kafka sink can route to the replay overflow topic. Same rationale
    /// as `overflow_limiter` above.
    pub replay_overflow_limiter: Option<Arc<RedisLimiter>>,
    pub capture_v1_scatter_gather_min_batch: usize,
    pub ai_gateway_signing_secret: Option<String>,
    /// Best-effort v2 ingestion warnings emitter (fire-and-forget Kafka
    /// producer behind a per-(token, type) throttle). `None` when disabled —
    /// emit points skip on `is_none()`, same optionality pattern as
    /// `overflow_limiter` / `event_restriction_service`. Never awaited and
    /// never allowed to fail a request.
    pub ingestion_warning_emitter: Option<Arc<dyn WarningEmitter>>,
    /// Deployment capture mode. Threaded into the analytics processing paths
    /// (legacy and v1) so mode-specific policy — Import skips the global rate
    /// limiter and drops non-historical batches — lives with the pipeline.
    pub capture_mode: CaptureMode,
}

#[derive(Clone, Copy)]
pub struct HistoricalConfig {
    pub enable_historical_rerouting: bool,
    pub historical_rerouting_threshold_days: i64,
}

impl HistoricalConfig {
    pub fn new(
        enable_historical_rerouting: bool,
        historical_rerouting_threshold_days: i64,
    ) -> Self {
        HistoricalConfig {
            enable_historical_rerouting,
            historical_rerouting_threshold_days,
        }
    }

    pub fn should_reroute(&self, data_type: DataType, timestamp: DateTime<Utc>) -> bool {
        if !self.enable_historical_rerouting {
            return false;
        }

        if data_type != DataType::AnalyticsMain {
            return false;
        }

        let days_stale = ChronoDuration::days(self.historical_rerouting_threshold_days);
        let threshold = Utc::now() - days_stale;
        timestamp <= threshold
    }
}

async fn index() -> &'static str {
    "capture"
}

#[allow(clippy::too_many_arguments)]
pub fn router<TZ: TimeSource + Send + Sync + 'static, R: Client + Send + Sync + 'static>(
    timesource: TZ,
    readiness: ReadinessHandler,
    liveness: LivenessHandler,
    outputs: Arc<OutputRegistry>,
    redis: Arc<R>,
    global_rate_limiter_token_distinctid: Option<Arc<GlobalRateLimiter>>,
    quota_limiter: CaptureQuotaLimiter,
    token_dropper: TokenDropper,
    event_restriction_service: Option<EventRestrictionService>,
    recorder_handle: Option<PrometheusHandle>,
    capture_mode: CaptureMode,
    concurrency_limit: Option<usize>,
    event_payload_size_limit: usize,
    enable_historical_rerouting: bool,
    historical_rerouting_threshold_days: i64,
    is_mirror_deploy: bool,
    verbose_sample_percent: f32,
    ai_max_sum_of_parts_bytes: usize,
    ai_max_event_bytes: impl Into<AiEventSizeCaps>,
    body_chunk_read_timeout_ms: Option<u64>,
    body_read_chunk_size_kb: usize,
    capture_v1_max_compressed_body_bytes: usize,
    capture_v1_max_decompressed_body_bytes: usize,
    overflow_limiter: Option<Arc<OverflowLimiter>>,
    ai_events_overflow_limiter: Option<Arc<OverflowLimiter>>,
    ai_byte_rate_limiter: Option<Arc<GlobalRateLimiter>>,
    replay_overflow_limiter: Option<Arc<RedisLimiter>>,
    capture_v1_scatter_gather_min_batch: usize,
    ai_gateway_signing_secret: Option<String>,
    ingestion_warning_emitter: Option<Arc<dyn WarningEmitter>>,
) -> Router {
    let state = State {
        outputs,
        timesource: Arc::new(timesource),
        redis,
        global_rate_limiter_token_distinctid,
        quota_limiter: Arc::new(quota_limiter),
        event_payload_size_limit,
        token_dropper: Arc::new(token_dropper),
        event_restriction_service,
        historical_cfg: HistoricalConfig::new(
            enable_historical_rerouting,
            historical_rerouting_threshold_days,
        ),
        is_mirror_deploy,
        verbose_sample_percent,
        ai_max_sum_of_parts_bytes,
        ai_max_event_bytes: ai_max_event_bytes.into(),
        body_chunk_read_timeout: body_chunk_read_timeout_ms.map(Duration::from_millis),
        body_read_chunk_size_kb,
        capture_v1_max_compressed_body_bytes,
        capture_v1_max_decompressed_body_bytes,
        overflow_limiter,
        ai_events_overflow_limiter,
        ai_byte_rate_limiter,
        replay_overflow_limiter,
        capture_v1_scatter_gather_min_batch,
        ai_gateway_signing_secret,
        ingestion_warning_emitter,
        capture_mode,
    };

    // Very permissive CORS policy, as old SDK versions
    // and reverse proxies might send funky headers.
    let cors = CorsLayer::new()
        .allow_methods([Method::GET, Method::POST, Method::OPTIONS])
        .allow_headers(AllowHeaders::mirror_request())
        .allow_credentials(true)
        .allow_origin(AllowOrigin::mirror_request());

    let test_router = Router::new()
        .route(
            "/test/black_hole",
            post(test_endpoint::test_black_hole)
                .get(test_endpoint::test_black_hole)
                .options(v0_endpoint::options),
        )
        .route(
            "/test/black_hole/",
            post(test_endpoint::test_black_hole)
                .get(test_endpoint::test_black_hole)
                .options(v0_endpoint::options),
        )
        .layer(DefaultBodyLimit::max(BATCH_BODY_SIZE))
        .layer(Extension(WireBodyLimit(BATCH_BODY_SIZE)));

    let batch_router = Router::new()
        .route(
            "/batch",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/batch/",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .layer(DefaultBodyLimit::max(BATCH_BODY_SIZE))
        .layer(Extension(WireBodyLimit(BATCH_BODY_SIZE)));

    // AI events: the same batch handler as `/batch`, on a dedicated path so the
    // ingress can route them to the capture-ai deployment and keep AI and
    // analytics workloads isolated. Its own router rather than a member of
    // `batch_router` so capture-ai can serve this path without also serving the
    // analytics batch and event routes.
    let ai_batch_router = Router::new()
        .route(
            "/i/v0/ai/batch",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/i/v0/ai/batch/",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .layer(DefaultBodyLimit::max(AI_BODY_SIZE))
        .layer(Extension(WireBodyLimit(AI_BODY_SIZE)));

    let event_router = Router::new()
        .route(
            "/i/v0/e",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/i/v0/e/",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/e",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/e/",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/track",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/track/",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/engage",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/engage/",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/capture",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .route(
            "/capture/",
            post(v0_endpoint::event)
                .get(v0_endpoint::event)
                .options(v0_endpoint::options),
        )
        .layer(DefaultBodyLimit::max(BATCH_BODY_SIZE))
        .layer(Extension(WireBodyLimit(BATCH_BODY_SIZE)));

    let drain_readiness = readiness.clone();
    let status_router = Router::new()
        .route("/", get(index))
        .route(
            "/_readiness",
            get(move || {
                let r = readiness.clone();
                async move { r.check().await }
            }),
        )
        .route(
            "/_liveness",
            get(move || {
                let l = liveness.clone();
                async move { l.check() }
            }),
        );

    let recordings_router = Router::new()
        .route(
            "/s",
            post(v0_endpoint::recording)
                .get(v0_endpoint::recording)
                .options(v0_endpoint::options),
        )
        .route(
            "/s/",
            post(v0_endpoint::recording)
                .get(v0_endpoint::recording)
                .options(v0_endpoint::options),
        )
        .layer(DefaultBodyLimit::max(RECORDING_BODY_SIZE))
        .layer(Extension(WireBodyLimit(RECORDING_BODY_SIZE)));

    // AI endpoint body limit is 110% of max sum of parts to account for multipart overhead
    let ai_body_limit = (state.ai_max_sum_of_parts_bytes as f64 * 1.1) as usize;

    let ai_router = Router::new()
        .route(
            "/i/v0/ai",
            post(ai_endpoint::ai_handler).options(ai_endpoint::options),
        )
        .route(
            "/i/v0/ai/",
            post(ai_endpoint::ai_handler).options(ai_endpoint::options),
        )
        .layer(DefaultBodyLimit::max(ai_body_limit));

    let otel_router = Router::new()
        .route(
            "/i/v0/ai/otel",
            post(otel::otel_handler).options(otel::options),
        )
        .route(
            "/i/v0/ai/otel/",
            post(otel::otel_handler).options(otel::options),
        )
        // OTLP exporters configured with the generic `OTEL_EXPORTER_OTLP_ENDPOINT`
        // append the signal path to it. Only traces are accepted, so logs and
        // metrics exports still get a 404.
        .route(
            "/i/v0/ai/otel/v1/traces",
            post(otel::otel_handler).options(otel::options),
        )
        .layer(DefaultBodyLimit::max(otel::OTEL_BODY_SIZE));

    // Each deployment registers its own ingress and nothing else. The AI paths
    // (`/i/v0/ai*`) belong to capture-ai and the analytics paths to
    // capture-analytics; the ingress has always routed them that way, so a
    // deployment serving the other set is surface no traffic reaches and no
    // restriction slice covers. `Pipeline::for_capture_mode` loads exactly the
    // pipelines each set can produce to, so the two must stay in step.
    //
    // `$ai_*` events still reach capture-analytics — on `/batch`, from SDKs that
    // send everything to one endpoint. Those divert to the AI lane by event
    // name; that is unrelated to which paths are registered here.
    let router = match capture_mode {
        CaptureMode::Events => Router::new()
            .merge(batch_router)
            .merge(event_router)
            .merge(test_router),
        CaptureMode::Ai => Router::new()
            .merge(ai_batch_router)
            .merge(ai_router)
            .merge(otel_router),
        // Import is an analytics deployment restricted to backfills, so it
        // serves the analytics paths. It must never register ai_router or
        // otel_router for a second reason on top of the split above: those
        // handlers build their own ProcessingContext with
        // `historical_migration: false`, so they sidestep both Import gates
        // (historical-only drop and GRL bypass) and would return a false 200
        // for events this deployment silently discards.
        CaptureMode::Import => Router::new()
            .merge(batch_router)
            .merge(event_router)
            .merge(test_router),
        CaptureMode::Recordings => Router::new().merge(recordings_router),
    };

    // `Router::merge` keeps the merged-in router's default fallback, so without
    // this the v1 router (merged last) would serve every unmatched request.
    let mut router = router.fallback(|| async { StatusCode::NOT_FOUND });

    if let Some(limit) = concurrency_limit {
        router = router.layer(ConcurrencyLimitLayer::new(limit));
    }

    // keep healthchecks outside the concurrency limit so they stay responsive under load
    router = router.merge(status_router);

    // Legacy CORS is applied before the v1 router is merged so it stays
    // scoped to v0/status routes; v1 ships its own policy.
    router = router.layer(cors);

    // Merged after every legacy layer above: the v1 router owns its full
    // middleware stack (CORS, limits) and applies the same per-route
    // concurrency cap to its own routes.
    //
    // Matched exhaustively, like the legacy route gating above: a new capture
    // mode must declare whether it serves each v1 endpoint instead of silently
    // defaulting to "no v1 routes" and 404ing its traffic.
    let serves_v1_analytics = match capture_mode {
        CaptureMode::Events | CaptureMode::Import => true,
        // `/i/v1/analytics/events` is an analytics endpoint: it accepts any
        // event name and its traffic is governed by analytics restrictions,
        // which capture-ai no longer loads.
        CaptureMode::Ai | CaptureMode::Recordings => false,
    };
    let serves_v1_ai_events = match capture_mode {
        // `/i/v1/ai/events` belongs to capture-ai the way the v0 AI paths do:
        // that deployment produces straight to the AI topic and sizes its
        // ceilings for AI events. See `v1::analytics::router::ai_routes` for
        // why the shared handler needs no AI-specific branch.
        CaptureMode::Ai => true,
        CaptureMode::Events | CaptureMode::Import | CaptureMode::Recordings => false,
    };
    if serves_v1_analytics || serves_v1_ai_events {
        router = router.merge(crate::v1::router::router(crate::v1::router::RouterConfig {
            concurrency_limit,
            max_compressed_body_bytes: state.capture_v1_max_compressed_body_bytes,
            serves_analytics: serves_v1_analytics,
            serves_ai_events: serves_v1_ai_events,
        }));
    }

    // The default span records the full URI, and a sender can put a key in the query string.
    let router = router
        .layer(
            TraceLayer::new_for_http().make_span_with(|request: &Request<Body>| {
                tracing::debug_span!(
                    "request",
                    method = %request.method(),
                    path = %request.uri().path(),
                    version = ?request.version(),
                )
            }),
        )
        .layer(axum::middleware::from_fn(track_metrics))
        .layer(axum::middleware::from_fn_with_state(
            drain_readiness,
            close_connection_unless_ready,
        ))
        .layer(SetSensitiveRequestHeadersLayer::new([
            header::AUTHORIZATION,
            header::PROXY_AUTHORIZATION,
            header::COOKIE,
        ]))
        .with_state(state);

    // The caller installs the recorder, before anything can emit; here we only
    // expose its output. `None` for tests and library use, which have no
    // recorder of their own.
    if let Some(recorder_handle) = recorder_handle {
        router.route("/metrics", get(move || ready(recorder_handle.render())))
    } else {
        router
    }
}

/// Once the pod drains, asks HTTP/1.1 clients to close the connection after this response.
/// Their next request opens a new connection through the Service, which no longer routes to
/// this pod. Without it, a client that pools keep-alive connections keeps sending on this pod
/// until shutdown closes the connection under it.
async fn close_connection_unless_ready(
    axum::extract::State(readiness): axum::extract::State<ReadinessHandler>,
    request: Request<Body>,
    next: Next,
) -> Response {
    let mut response = next.run(request).await;
    if !readiness.is_ready() {
        response
            .headers_mut()
            .insert(header::CONNECTION, HeaderValue::from_static("close"));
    }
    response
}

#[cfg(test)]
mod tests {
    use std::time::Duration as StdDuration;

    #[tokio::test]
    async fn test_body_chunk_timeout_fires_on_stalled_upload() {
        use crate::extractors::extract_body_with_timeout;
        use axum::body::Body;
        use bytes::Bytes;
        use futures::{stream, StreamExt};

        // Create a stream that yields one chunk then stalls
        let chunks: Vec<Result<Bytes, std::io::Error>> = vec![Ok(Bytes::from("partial data"))];
        let slow_stream = stream::iter(chunks).chain(stream::pending());
        let body = Body::from_stream(slow_stream);

        // Use a short chunk timeout
        let timeout = Some(StdDuration::from_millis(100));
        let result = extract_body_with_timeout(body, 1024 * 1024, timeout, 256, "/test").await;

        // Should get a BodyReadTimeout error
        assert!(matches!(
            result,
            Err(crate::api::CaptureError::BodyReadTimeout)
        ));
    }

    #[tokio::test]
    async fn test_body_chunk_timeout_disabled_when_none() {
        use crate::extractors::extract_body_with_timeout;
        use axum::body::Body;

        // Normal body with no timeout
        let body = Body::from(r#"{"event": "test"}"#);
        let result = extract_body_with_timeout(body, 1024 * 1024, None, 256, "/test").await;

        assert!(result.is_ok());
        assert_eq!(result.unwrap(), r#"{"event": "test"}"#.as_bytes());
    }
}
