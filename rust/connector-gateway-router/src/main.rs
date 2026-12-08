use std::sync::Arc;
use std::time::Duration;

use axum::http::StatusCode;
use axum::{routing::get, Router};
use common_grpc::GrpcMetricsLayer;
use common_worker_routing::{
    DiscoveryMode, EndpointSliceDiscovery, HealthProbe, RegistrySettings, StaticDiscovery,
    WorkerDiscovery, WorkerRegistry,
};
use connector_gateway_router::config::{Config, ProbeMode};
use connector_gateway_router::grpc_labels::BoundedLabelsLayer;
use connector_gateway_router::metrics::{
    METRIC_PREFIX, REQUEST_DURATION_SECONDS, RESPONSE_BYTES, TRANSPORT_TLS,
};
use connector_gateway_router::pool::{Backends, ChannelSettings, WorkerPool};
use connector_gateway_router::probe::{FlightHealthProbe, HttpHealthProbe};
use connector_gateway_router::service::ConnectorRouter;
use connector_gateway_router::startup::Security;
use connector_gateway_router::tls::{self, HandshakeLimits};
use envconfig::Envconfig;
use lifecycle::{ComponentOptions, Manager};
use metrics::gauge;
use metrics_exporter_prometheus::{Matcher, PrometheusBuilder, PrometheusHandle};
use metrics_util::MetricKindMask;
use tonic::transport::Server;
use tracing::level_filters::LevelFilter;
use tracing_subscriber::layer::SubscriberExt;
use tracing_subscriber::util::SubscriberInitExt;
use tracing_subscriber::{fmt, EnvFilter};

common_alloc::used!();

const REAP_INTERVAL: Duration = Duration::from_secs(1);
const METRIC_UPKEEP_INTERVAL: Duration = Duration::from_secs(5);
const METRIC_IDLE_TIMEOUT: Duration = Duration::from_secs(15 * 60);

fn install_metrics_recorder() -> PrometheusHandle {
    const DURATION_BUCKETS_SECONDS: &[f64] = &[
        0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0,
    ];
    const SIZE_BUCKETS_BYTES: &[f64] = &[
        256.0, 1024.0, 4096.0, 16384.0, 65536.0, 262144.0, 1048576.0, 4194304.0, 16777216.0,
    ];
    PrometheusBuilder::new()
        .add_global_label("service", "connector-gateway-router")
        // Per-worker counters and histograms are labelled by pod address; drop
        // the series of workers that left. Gauges stay: the registry writes its
        // health gauges only on a change, so a timeout would drop live workers.
        .idle_timeout(
            MetricKindMask::COUNTER | MetricKindMask::HISTOGRAM,
            Some(METRIC_IDLE_TIMEOUT),
        )
        .set_buckets_for_metric(
            Matcher::Full(REQUEST_DURATION_SECONDS.to_string()),
            DURATION_BUCKETS_SECONDS,
        )
        .expect("valid buckets")
        .set_buckets_for_metric(
            Matcher::Full(RESPONSE_BYTES.to_string()),
            SIZE_BUCKETS_BYTES,
        )
        .expect("valid buckets")
        .install_recorder()
        .expect("failed to install the metrics recorder")
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    rustls::crypto::ring::default_provider()
        .install_default()
        .expect("failed to install the rustls crypto provider");

    let config = Config::init_from_env().expect("invalid configuration");
    if let Err(e) = config.validate() {
        panic!("invalid configuration: {e}");
    }
    let security = match Security::from_config(&config) {
        Ok(security) => security,
        Err(e) => panic!("refusing to start: {e}"),
    };
    let recorder = install_metrics_recorder();
    {
        // Histogram samples wait in the recorder until upkeep drains them;
        // without this task only a scrape would, so memory grows while no
        // scraper reads.
        let recorder = recorder.clone();
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(METRIC_UPKEEP_INTERVAL);
            loop {
                tick.tick().await;
                recorder.run_upkeep();
            }
        });
    }

    tracing_subscriber::registry()
        .with(fmt::layer().with_target(true).with_level(true))
        .with(
            EnvFilter::builder()
                .with_default_directive(LevelFilter::INFO.into())
                .from_env_lossy(),
        )
        .init();

    tracing::info!(
        grpc_address = %config.grpc_address,
        metrics_port = config.metrics_port,
        discovery = ?config.worker_discovery_mode,
        worker_service = %config.worker_service_name,
        worker_port = config.worker_port,
        probe = ?config.health_probe_mode,
        team_concurrency_cap = config.team_concurrency_cap,
        router_replicas = config.router_replicas,
        team_cap_overrides = config.team_concurrency_overrides.0.len(),
        checks_callers = security.checks_callers,
        max_deadline_ms = config.max_deadline().as_millis() as u64,
        "starting connector-gateway-router"
    );
    if let Some(warning) = config.max_deadline_warning() {
        tracing::warn!("{warning}");
    }

    let mut manager = Manager::builder("connector-gateway-router")
        .with_global_shutdown_timeout(config.global_shutdown_timeout())
        .build();
    // The Flight server drains first; discovery, probes and the reaper stop
    // after it, so calls still in flight keep their workers.
    let grpc_handle = manager.register(
        "grpc-server",
        ComponentOptions::new().with_graceful_shutdown(config.grpc_graceful_shutdown()),
    );
    let pool_handle = manager.register(
        "worker-pool",
        ComponentOptions::new()
            .with_graceful_shutdown(Duration::from_secs(5))
            .with_shutdown_phase(1),
    );
    let metrics_handle = manager.register(
        "metrics-server",
        ComponentOptions::new().is_observability(true),
    );
    let readiness = manager.readiness_handler();
    let liveness = manager.liveness_handler();
    let monitor = manager.monitor_background();

    if !security.checks_callers {
        tracing::warn!(
            "CONNECTOR_GATEWAY_INSECURE_DEV is set without token keys: callers are not checked"
        );
        if !config.grpc_address.ip().is_loopback() {
            tracing::warn!(
                address = %config.grpc_address,
                "insecure mode listens beyond loopback; other hosts can reach the router"
            );
        }
    }
    let channel_settings = ChannelSettings {
        tls: security.worker_tls,
        ..config.channel_settings()
    };
    let worker_tls_on = channel_settings.tls.is_some();
    let listener_tls_on = security.server_tls.is_some();
    tracing::info!(
        listener = if listener_tls_on { "tls" } else { "plaintext" },
        upstream = if worker_tls_on { "tls" } else { "plaintext" },
        "transport of the Flight listener and of the channels to the workers"
    );
    gauge!(TRANSPORT_TLS, "side" => "listener").set(f64::from(u8::from(listener_tls_on)));
    gauge!(TRANSPORT_TLS, "side" => "upstream").set(f64::from(u8::from(worker_tls_on)));
    let backends = Arc::new(Backends::new(channel_settings));
    let probe_timeout = config.probe_interval() / 2;
    let probe_mode = match (config.health_probe_mode, worker_tls_on) {
        (ProbeMode::Auto, true) => ProbeMode::Flight,
        (ProbeMode::Auto, false) => ProbeMode::Http,
        (mode, _) => mode,
    };
    tracing::info!(probe = ?probe_mode, "worker health probe");
    let probe: Arc<dyn HealthProbe> = match probe_mode {
        ProbeMode::Http | ProbeMode::Auto => Arc::new(HttpHealthProbe::new(
            config.health_probe_port,
            config.health_probe_path.clone(),
            probe_timeout,
        )),
        ProbeMode::Flight => Arc::new(FlightHealthProbe::new(Arc::clone(&backends), probe_timeout)),
    };
    let registry = Arc::new(WorkerRegistry::new(
        &[],
        RegistrySettings::new(config.health_config(), METRIC_PREFIX).with_probe(probe),
    ));
    let pool = Arc::new(WorkerPool::new(
        Arc::clone(&registry),
        Arc::clone(&backends),
        config.worker_slots,
    ));

    let pool_token = pool_handle.shutdown_token();
    Arc::clone(&registry).start_probing(pool_token.clone());
    let discovery: Box<dyn WorkerDiscovery> = match config.worker_discovery_mode {
        DiscoveryMode::Static => Box::new(StaticDiscovery::new(config.static_worker_urls())),
        DiscoveryMode::EndpointSlice => {
            let client = kube::Client::try_default().await?;
            Box::new(EndpointSliceDiscovery::new(
                client,
                config.worker_namespace()?,
                config.worker_service_name.clone(),
                config.worker_port,
            ))
        }
    };
    let discovery_task = discovery.start(Arc::clone(&registry), pool_token.clone());

    {
        let pool = Arc::clone(&pool);
        tokio::spawn(async move {
            let _guard = pool_handle.process_scope();
            let mut tick = tokio::time::interval(REAP_INTERVAL);
            loop {
                tokio::select! {
                    _ = pool_token.cancelled() => break,
                    _ = tick.tick() => pool.reap(|_| {}),
                }
            }
            if let Some(task) = discovery_task {
                task.abort();
            }
        });
    }

    let metrics_port = config.metrics_port;
    {
        let pool = Arc::clone(&pool);
        tokio::spawn(async move {
            let _guard = metrics_handle.process_scope();
            let app = Router::new()
                .route(
                    "/_readiness",
                    get(move || {
                        let readiness = readiness.clone();
                        let pool = Arc::clone(&pool);
                        async move {
                            if !pool.is_ready() {
                                return StatusCode::SERVICE_UNAVAILABLE;
                            }
                            readiness.check().await
                        }
                    }),
                )
                .route("/_liveness", get(move || async move { liveness.check() }))
                .route(
                    "/metrics",
                    get(move || std::future::ready(recorder.render())),
                );
            let bind = format!("0.0.0.0:{metrics_port}");
            let listener = match tokio::net::TcpListener::bind(&bind).await {
                Ok(listener) => listener,
                Err(e) => {
                    metrics_handle.signal_failure(format!("failed to bind the metrics port: {e}"));
                    return;
                }
            };
            tracing::info!("metrics server listening on {bind}");
            if let Err(e) = axum::serve(listener, app)
                .with_graceful_shutdown(metrics_handle.shutdown_signal())
                .await
            {
                metrics_handle.signal_failure(format!("metrics server error: {e}"));
            }
        });
    }

    let router =
        ConnectorRouter::new(Arc::clone(&pool), config.router_settings()).with_gate(security.gate);
    let grpc_address = config.grpc_address;
    let mut server = Server::builder()
        .http2_keepalive_interval(config.grpc_keepalive_interval())
        .http2_keepalive_timeout(Some(config.grpc_keepalive_timeout()))
        // Bounds the time to read a request and produce the response head,
        // whatever deadline the caller sends.
        .timeout(config.router_settings().deadline.max);
    if let Some(age) = config.grpc_max_connection_age() {
        server = server.max_connection_age(age);
    }
    let server_tls = security.server_tls;
    tokio::spawn(async move {
        let _guard = grpc_handle.process_scope();
        let listener = match tokio::net::TcpListener::bind(grpc_address).await {
            Ok(listener) => listener,
            Err(e) => {
                grpc_handle.signal_failure(format!("failed to bind the Flight port: {e}"));
                return;
            }
        };
        tracing::info!(
            tls = server_tls.is_some(),
            "Flight server listening on {grpc_address}"
        );
        // Bounded labels sits outside the metrics layer, so it runs first.
        let router = server
            .layer(BoundedLabelsLayer)
            .layer(GrpcMetricsLayer)
            .add_service(router.into_server());
        let result = match server_tls {
            Some(config) => {
                let incoming = tls::incoming(
                    listener,
                    config,
                    HandshakeLimits::default(),
                    grpc_handle.shutdown_token(),
                );
                router
                    .serve_with_incoming_shutdown(incoming, grpc_handle.shutdown_signal())
                    .await
            }
            None => {
                let incoming = tokio_stream::wrappers::TcpListenerStream::new(listener);
                router
                    .serve_with_incoming_shutdown(incoming, grpc_handle.shutdown_signal())
                    .await
            }
        };
        if let Err(e) = result {
            grpc_handle.signal_failure(format!("Flight server error: {e}"));
        }
    });

    monitor.wait().await?;
    Ok(())
}
