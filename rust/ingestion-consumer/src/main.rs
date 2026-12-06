// @hierarchy app

mod debug_api;

use std::sync::Arc;
use std::time::Duration;

use anyhow::{Context, Result};
use axum::response::IntoResponse;
use axum::routing::get;
use axum::Router;
use common_kafka_consumer::AssignmentEpoch;
use common_log_redaction::{ScrubbingFields, ScrubbingMakeWriter};
use envconfig::Envconfig;
use futures::future::ready;
use lifecycle::{ComponentOptions, Handle, LivenessHandler, Manager};
use metrics_exporter_prometheus::{Matcher, PrometheusBuilder, PrometheusHandle};
use tokio::net::TcpListener;
use tokio_util::sync::CancellationToken;
use tracing::{error, info, warn};
use tracing_subscriber::fmt;
use tracing_subscriber::layer::SubscriberExt;
use tracing_subscriber::util::SubscriberInitExt;
use tracing_subscriber::{EnvFilter, Layer};

use ingestion_consumer::batcher::worker_pool::WorkerPoolSource;
use ingestion_consumer::batcher::{Batcher, BatcherObserver};
use ingestion_consumer::config::{Config, GRACEFUL_SHUTDOWN, LIVENESS_DEADLINE};
use ingestion_consumer::consumer::IngestionConsumer;
use ingestion_consumer::debug_recorder::DebugRecorder;
use ingestion_consumer::discovery::{
    DiscoveryMode, EndpointSliceDiscovery, StaticDiscovery, WorkerDiscovery,
};
use ingestion_consumer::grpc_transport::{GrpcPort, GrpcTransport};
use ingestion_consumer::routing::RoutingStrategy;
use ingestion_consumer::startup_gate::{wait_for_peer_list, ConsumerReadiness};
use ingestion_consumer::worker_registry::{WorkerRegistry, WorkerRegistryConfig};

common_alloc::used!();

fn main() -> Result<()> {
    // Install a process-wide rustls CryptoProvider before any TLS use. kube's
    // HTTPS client (EndpointSlice discovery) uses rustls 0.23, which can't
    // auto-pick a provider with both aws-lc-rs and ring compiled in — it panics.
    // Matches personhog-router / cymbal / kafka-assigner.
    rustls::crypto::ring::default_provider()
        .install_default()
        .expect("failed to install rustls ring CryptoProvider");

    let config = Config::init_from_env()
        .context("Failed to load configuration from environment variables")?;
    config
        .request_budget()
        .map_err(|err| anyhow::anyhow!("invalid request budget: {err}"))?;
    config
        .partition_budget()
        .map_err(|err| anyhow::anyhow!("invalid partition budget: {err}"))?;
    config
        .in_flight_limit()
        .map_err(|err| anyhow::anyhow!("invalid in-flight limit: {err}"))?;
    config
        .revoke_drain_timeout()
        .map_err(|err| anyhow::anyhow!("invalid revoke drain timeout: {err}"))?;

    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .context("Failed to build tokio runtime")?;

    let result = runtime.block_on(async_main(config));
    // A blocking commit that outlived its timeout must not hold the exit.
    runtime.shutdown_timeout(Duration::from_secs(5));
    result
}

async fn async_main(config: Config) -> Result<()> {
    init_tracing();

    info!("Starting ingestion consumer");

    // Keep the returned agents alive for the duration of the program.
    // Fails gracefully - logs error but doesn't prevent service from starting.
    let _profiling_agents = match config.continuous_profiling.start_agent() {
        Ok(agents) => agents,
        Err(e) => {
            error!("Failed to start continuous profiling agent: {e:#}");
            None
        }
    };

    // Lifecycle manager handles signals, health, and shutdown coordination
    let mut manager = Manager::builder("ingestion-consumer")
        .with_global_shutdown_timeout(Duration::from_secs(90))
        .build();

    let consumer_handle = manager.register(
        "consumer",
        ComponentOptions::new()
            .with_graceful_shutdown(GRACEFUL_SHUTDOWN)
            .with_liveness_deadline(LIVENESS_DEADLINE)
            .with_stall_threshold(3),
    );

    let metrics_handle =
        manager.register("metrics", ComponentOptions::new().is_observability(true));

    let readiness = ConsumerReadiness::new(manager.readiness_handler());
    let liveness = manager.liveness_handler();

    let recorder_handle = install_prometheus_recorder(&config);

    let guard = manager.monitor_background();

    // Debug event recorder: a bounded in-memory event buffer plus live
    // broadcast, injected into every component below and served by the /debug
    // API (consumed by the ingestion control plane UI).
    let debug_recorder = build_debug_recorder(&config);

    // Build the worker health registry empty; the discovery provider below
    // populates it (statically from config, or dynamically from EndpointSlices).
    let registry_config = WorkerRegistryConfig::from(&config);
    let mut registry = WorkerRegistry::new(&[], registry_config);
    if let Some(recorder) = &debug_recorder {
        registry.set_debug_recorder(Arc::clone(recorder));
    }
    let registry = Arc::new(registry);

    // Probe tasks run until shutdown.
    let probe_token = CancellationToken::new();
    Arc::clone(&registry).start_probing(probe_token.clone());

    let discovery_token = CancellationToken::new();
    let peer_tracker = start_peer_tracker(&config, &discovery_token).await?;

    let pool_source = worker_pool_source(&config, &registry, &peer_tracker);

    // The process-wide assignment epoch: bumped by the consumer's rebalance
    // context, stamped by the transport on wire sub-batches and by the
    // batcher on group completions. Created here so one counter serves all
    // three.
    let assignment_epoch = AssignmentEpoch::new();
    let transport = build_grpc_transport(&config, assignment_epoch);

    // The batcher owns the dispatch orchestration; the consumer loop only
    // submits polls to it and reads group completions back.
    let state_machine = config
        .batcher_state_machine()
        .map_err(|err| anyhow::anyhow!("invalid batcher configuration: {err}"))?;
    let (batcher, batcher_outputs) = Batcher::new(
        state_machine,
        pool_source.clone(),
        Arc::clone(&transport),
        debug_recorder.clone(),
    );

    // Select the worker discovery provider and start it (static applies the
    // configured list immediately; endpointslice watches and keeps in sync).
    let discovery = worker_discovery(&config).await?;
    let _discovery_handle = discovery.start(Arc::clone(&registry), discovery_token.clone());

    // Build and serve the health/metrics HTTP server BEFORE gating on worker
    // discovery. Otherwise /_readiness and /_liveness stay unbound while we wait
    // for the first workers, so kubelet sees "connection refused" instead of a
    // proper 503 — and since /_liveness is meant to always answer 200, an unbound
    // port lets the liveness probe kill the pod mid-startup.
    let mut app = health_router(&readiness, &liveness, recorder_handle);

    // Debug API: fast load snapshots, a full state snapshot, and the live SSE
    // event feed, consumed by the ingestion control plane UI. Only mounted
    // when DEBUG_API_ENABLED.
    if let Some(recorder) = &debug_recorder {
        app = app.merge(debug_api::routes(debug_api::DebugApi {
            recorder: Arc::clone(recorder),
            registry: Arc::clone(&registry),
            pool_source: pool_source.clone(),
            observer: batcher.observer(),
            peer_tracker: peer_tracker.clone(),
            group_id: config.ingestion_consumer_group_id.clone(),
            secret: Arc::from(config.debug_api_secret.as_str()),
        }));
    }

    let bind = config.bind_address();
    info!(address = %bind, "Health/metrics server starting");
    let listener = TcpListener::bind(&bind).await?;
    tokio::spawn(async move {
        if let Err(err) = axum::serve(listener, app)
            .with_graceful_shutdown(metrics_handle.shutdown_signal())
            .await
        {
            error!(error = %err, "Health/metrics server error");
        }
        metrics_handle.work_completed();
    });

    // For dynamic discovery, wait for the first workers before consuming so the
    // first batch has somewhere to route. Readiness stays 503 until the gate
    // opens below; the server above keeps the probes answering during the wait.
    if config.worker_discovery_mode == DiscoveryMode::EndpointSlice {
        wait_for_first_workers(&registry, &consumer_handle).await;
    }

    if config.routing_strategy == RoutingStrategy::Aperture {
        if let Some(tracker) = &peer_tracker {
            wait_for_peer_list(tracker, &config.peer_service_name, &consumer_handle).await;
        }
    }

    spawn_drain_reaper(
        Arc::clone(&registry),
        Arc::clone(&transport),
        batcher.observer(),
        probe_token.clone(),
    );

    readiness.open();
    let consumer = IngestionConsumer::new(
        &config,
        batcher,
        batcher_outputs,
        transport,
        consumer_handle,
        debug_recorder,
    )
    .context("Failed to create Kafka consumer")?;

    tokio::spawn(async move {
        consumer.process().await;
        // Cancel background tasks once the consumer loop exits.
        probe_token.cancel();
        discovery_token.cancel();
    });

    guard.wait().await?;

    info!("Ingestion consumer stopped");
    Ok(())
}

fn init_tracing() {
    let is_debug = std::env::var("RUST_LOG")
        .map(|v| v.contains("debug"))
        .unwrap_or(false);

    let log_layer = if is_debug {
        fmt::layer()
            .fmt_fields(ScrubbingFields)
            .with_target(true)
            .with_level(true)
            .with_ansi(true)
            .with_filter(
                EnvFilter::builder()
                    .with_default_directive(tracing::level_filters::LevelFilter::INFO.into())
                    .from_env_lossy(),
            )
            .boxed()
    } else {
        fmt::layer()
            .with_writer(ScrubbingMakeWriter::new(std::io::stdout))
            .json()
            .flatten_event(true)
            .with_current_span(true)
            .with_filter(
                EnvFilter::builder()
                    .with_default_directive(tracing::level_filters::LevelFilter::INFO.into())
                    .from_env_lossy(),
            )
            .boxed()
    };

    tracing_subscriber::registry().with(log_layer).init();
}

fn install_prometheus_recorder(config: &Config) -> Option<PrometheusHandle> {
    if config.export_prometheus {
        // Install Prometheus recorder with custom histogram buckets matching the
        // Node.js ingestion consumer, so existing dashboards and alerts work during switchover.
        let mut builder = PrometheusBuilder::new()
            .set_buckets_for_metric(
                Matcher::Full("ingestion_lag_ms_histogram".into()),
                &[
                    1_000.0, 2_000.0, 5_000.0, 10_000.0, 30_000.0, 60_000.0, 120_000.0, 300_000.0,
                    600_000.0, 900_000.0,
                ],
            )
            .expect("ingestion_lag_ms_histogram buckets")
            .set_buckets_for_metric(
                Matcher::Full("consumer_batch_size".into()),
                &[
                    0.0, 50.0, 100.0, 250.0, 500.0, 750.0, 1_000.0, 1_500.0, 2_000.0, 3_000.0,
                ],
            )
            .expect("consumer_batch_size buckets")
            .set_buckets_for_metric(
                Matcher::Full("consumer_batch_size_kb".into()),
                &[
                    0.0, 128.0, 512.0, 1_024.0, 5_120.0, 10_240.0, 20_480.0, 51_200.0, 102_400.0,
                    204_800.0,
                ],
            )
            .expect("consumer_batch_size_kb buckets")
            .set_buckets_for_metric(
                Matcher::Full("ingestion_consumer_request_queue_wait_seconds".into()),
                &[
                    0.005, 0.025, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0,
                ],
            )
            .expect("request_queue_wait buckets")
            .set_buckets_for_metric(
                Matcher::Full("ingestion_consumer_request_events".into()),
                &[
                    1.0, 10.0, 50.0, 100.0, 250.0, 500.0, 1_000.0, 2_500.0, 5_000.0,
                ],
            )
            .expect("request_events buckets")
            .set_buckets_for_metric(
                Matcher::Full("ingestion_consumer_request_bytes".into()),
                &[
                    1_024.0,
                    16_384.0,
                    65_536.0,
                    262_144.0,
                    1_048_576.0,
                    4_194_304.0,
                    16_777_216.0,
                ],
            )
            .expect("request_bytes buckets")
            .set_buckets_for_metric(
                Matcher::Full("ingestion_consumer_request_duration_seconds".into()),
                &[
                    0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 7.5, 10.0, 15.0, 20.0, 30.0, 45.0, 60.0,
                ],
            )
            .expect("request_duration buckets")
            .set_buckets_for_metric(
                Matcher::Full("ingestion_consumer_request_keys".into()),
                &[1.0, 2.0, 5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 500.0],
            )
            .expect("request_keys buckets")
            .set_buckets_for_metric(
                Matcher::Full("ingestion_consumer_budget_pause_seconds".into()),
                &[
                    1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1_200.0, 1_800.0,
                ],
            )
            .expect("budget_pause buckets");

        // Global default labels (match the Node.js `initializePrometheusLabels`
        // defaults): every metric carries ingestion_pipeline / ingestion_lane so
        // dashboards, alerts, and the lag-based KEDA autoscaler select this
        // consumer's series — notably `ingestion_lag_ms` for the scaling triggers.
        if let Some(pipeline) = config.ingestion_pipeline.as_deref() {
            builder = builder.add_global_label("ingestion_pipeline", pipeline);
        }
        if let Some(lane) = config.ingestion_lane.as_deref() {
            builder = builder.add_global_label("ingestion_lane", lane);
        }

        Some(
            builder
                .install_recorder()
                .expect("failed to install Prometheus recorder"),
        )
    } else {
        None
    }
}

/// `None` (the default) records nothing. Fail closed: enabling without the
/// dedicated secret mounts nothing rather than exposing the API
/// unauthenticated.
fn build_debug_recorder(config: &Config) -> Option<Arc<DebugRecorder>> {
    if config.debug_api_enabled && !config.debug_api_secret.is_empty() {
        Some(DebugRecorder::new(5_000, Duration::from_secs(900)))
    } else {
        if config.debug_api_enabled {
            error!("DEBUG_API_ENABLED is set but DEBUG_API_SECRET is empty; debug API disabled");
        }
        None
    }
}

/// Peer awareness: track this consumer's own ready replicas via its
/// Service's EndpointSlices, giving every pod a stable agreed index among
/// its peers (the basis for deterministic aperture routing). A missing or
/// invalid POD_IP disables peer awareness; a Kubernetes client that cannot be
/// built stops startup.
async fn start_peer_tracker(
    config: &Config,
    discovery_token: &CancellationToken,
) -> Result<Option<Arc<k8s_awareness::PeerTracker>>> {
    let peer_tracker: Option<Arc<k8s_awareness::PeerTracker>> =
        if config.peer_service_name.is_empty() {
            None
        } else if let Some(self_ip) = config.pod_ip.as_deref().and_then(|s| s.parse().ok()) {
            let client = kube::Client::try_default()
                .await
                .context("Failed to create Kubernetes client for peer discovery")?;
            let tracker = k8s_awareness::PeerTracker::new(self_ip);
            tracker.watch(
                client,
                config.worker_namespace.clone(),
                config.peer_service_name.clone(),
                discovery_token.clone(),
            );
            Some(tracker)
        } else {
            error!(
                pod_ip = ?config.pod_ip,
                "PEER_SERVICE_NAME is set but POD_IP is missing or invalid; peer awareness disabled"
            );
            None
        };
    Ok(peer_tracker)
}

fn worker_pool_source(
    config: &Config,
    registry: &Arc<WorkerRegistry>,
    peer_tracker: &Option<Arc<k8s_awareness::PeerTracker>>,
) -> WorkerPoolSource {
    let mut pool_source = WorkerPoolSource::new(Arc::clone(registry), config.routing_strategy);
    match peer_tracker {
        Some(tracker) => pool_source.set_aperture(Arc::clone(tracker), config.min_aperture),
        None if config.routing_strategy == RoutingStrategy::Aperture => {
            warn!(
                "INGESTION_ROUTING_STRATEGY=aperture without peer awareness (PEER_SERVICE_NAME); \
                 routing falls back to p2c over the full pool"
            );
        }
        None => {}
    }
    pool_source
}

fn build_grpc_transport(config: &Config, assignment_epoch: AssignmentEpoch) -> Arc<GrpcTransport> {
    let grpc_port = if config.ingestion_worker_grpc_port_offset > 0 {
        GrpcPort::OffsetFromHttp(config.ingestion_worker_grpc_port_offset)
    } else {
        GrpcPort::Fixed(config.ingestion_worker_grpc_port)
    };

    let mut transport = GrpcTransport::new(
        grpc_port,
        Duration::from_millis(config.ingestion_worker_stream_ack_timeout_ms),
    );
    transport.set_max_body_bytes(config.transport_max_body_bytes);
    transport.set_idle_close(Duration::from_millis(
        config.ingestion_worker_stream_idle_close_ms,
    ));
    transport.set_assignment_epoch(assignment_epoch);
    Arc::new(transport)
}

async fn worker_discovery(config: &Config) -> Result<Box<dyn WorkerDiscovery>> {
    let discovery: Box<dyn WorkerDiscovery> = match config.worker_discovery_mode {
        DiscoveryMode::Static => {
            let urls = config.worker_urls();
            if urls.is_empty() {
                anyhow::bail!("No worker addresses configured");
            }
            Box::new(StaticDiscovery::new(urls))
        }
        DiscoveryMode::EndpointSlice => {
            if config.worker_service_name.is_empty() {
                anyhow::bail!("WORKER_SERVICE_NAME is required for endpointslice discovery");
            }
            let client = kube::Client::try_default()
                .await
                .context("Failed to create Kubernetes client for EndpointSlice discovery")?;
            Box::new(EndpointSliceDiscovery::new(
                client,
                config.worker_namespace.clone(),
                config.worker_service_name.clone(),
                config.worker_port,
            ))
        }
    };
    Ok(discovery)
}

fn health_router(
    readiness: &ConsumerReadiness,
    liveness: &LivenessHandler,
    recorder_handle: Option<PrometheusHandle>,
) -> Router {
    let mut app = Router::new()
        .route("/", get(|| async { "ingestion consumer" }))
        .route(
            "/_readiness",
            get({
                let r = readiness.clone();
                move || {
                    let r = r.clone();
                    async move { r.check().await }
                }
            }),
        )
        .route(
            "/_liveness",
            get({
                let l = liveness.clone();
                move || {
                    let l = l.clone();
                    async move { l.check().into_response() }
                }
            }),
        );

    if let Some(handle) = recorder_handle {
        app = app.route("/metrics", get(move || ready(handle.render())));
    }
    app
}

async fn wait_for_first_workers(registry: &WorkerRegistry, consumer_handle: &Handle) {
    info!("Waiting for the first workers from EndpointSlice discovery");
    while registry.worker_count() == 0 {
        tokio::select! {
            _ = consumer_handle.shutdown_recv() => {
                info!("Shutdown received while waiting for worker discovery");
                break;
            }
            _ = tokio::time::sleep(Duration::from_millis(250)) => {}
        }
    }
}

/// Reap drained workers: once a departed worker has finished its in-flight
/// batches (or hit the drain timeout), remove it from the registry and prune
/// its transport semaphore. No-op in static mode (workers never drain).
fn spawn_drain_reaper(
    registry: Arc<WorkerRegistry>,
    transport: Arc<GrpcTransport>,
    observer: BatcherObserver,
    token: CancellationToken,
) {
    tokio::spawn(async move {
        loop {
            tokio::select! {
                _ = token.cancelled() => break,
                _ = tokio::time::sleep(Duration::from_secs(1)) => {}
            }
            // A worker that left the pool while idle has no in-flight to
            // resolve, so `on_sub_batch_resolved` never completes its drain.
            // Complete it here so it's reaped now rather than at the timeout.
            for worker in registry.draining_workers() {
                if !observer.has_in_flight(&worker) {
                    registry.complete_drain(&worker);
                }
            }
            for worker in registry.reapable_workers() {
                registry.remove_worker(&worker);
                transport.remove_worker(&worker);
            }
        }
    });
}
