//! Fake Flight workers and a router wired to them, all in process.

#![allow(dead_code)]
// Flight handlers and the call helper return tonic's `Status`.
#![allow(clippy::result_large_err)]

use std::collections::HashSet;
use std::net::SocketAddr;
use std::num::NonZeroU64;
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use common_worker_routing::{
    reconcile_membership, HealthConfig, HealthProbe, RegistrySettings, Router, RoutingStrategy,
    WorkerId, WorkerRegistry,
};
use connector_gateway_router::attempt::REFUSAL_MARKER;
use connector_gateway_router::auth::{body_sha256, unix_now, SigningKeys, TokenVerifier};
use connector_gateway_router::contract::CONTRACT_VERSION;
use connector_gateway_router::gate::{CallGate, TokenGate};
use connector_gateway_router::limits::{TeamCapOverrides, TeamLimits};
use connector_gateway_router::pool::{Backends, ChannelSettings, WorkerPool};
use connector_gateway_router::proto::flight_service_client::FlightServiceClient;
use connector_gateway_router::proto::flight_service_server::{FlightService, FlightServiceServer};
use connector_gateway_router::proto::{
    self, Action, ActionType, Criteria, Empty, FlightData, FlightDescriptor, FlightInfo,
    HandshakeRequest, HandshakeResponse, PollInfo, PutResult, SchemaResult, Ticket,
};
use connector_gateway_router::service::{ConnectorRouter, RouterSettings};
use connector_gateway_router::tls::{self, HandshakeLimits};
use futures::future::BoxFuture;
use futures::{Stream, StreamExt};
use tokio::net::TcpListener;
use tokio::sync::Semaphore;
use tokio_rustls::rustls::ServerConfig as RustlsServerConfig;
use tokio_stream::wrappers::TcpListenerStream;
use tokio_util::sync::CancellationToken;
use tonic::codec::Streaming;
use tonic::metadata::MetadataMap;
use tonic::transport::{
    Certificate, Channel, ClientTlsConfig, Endpoint, Identity, Server, ServerTlsConfig,
};
use tonic::{Code, Request, Response, Status};

/// The action of [`Harness::action`]. Idempotent in the contract.
pub const DEFAULT_ACTION: &str = "source.discover_schemas";

/// The smallest request body of `action` that the router accepts: the
/// contract version and the action.
pub fn contract_body(action: &str) -> Vec<u8> {
    format!(r#"{{"contract_version":{CONTRACT_VERSION},"action":"{action}"}}"#).into_bytes()
}

/// [`contract_body`] of [`DEFAULT_ACTION`].
pub fn body() -> Vec<u8> {
    contract_body(DEFAULT_ACTION)
}

/// A body of [`DEFAULT_ACTION`] of exactly `len` bytes.
pub fn padded_body(len: usize) -> Vec<u8> {
    let head =
        format!(r#"{{"contract_version":{CONTRACT_VERSION},"action":"{DEFAULT_ACTION}","pad":""#);
    let pad = len - head.len() - 2;
    format!("{head}{}\"}}", "x".repeat(pad)).into_bytes()
}

/// What a fake worker does with a `DoAction` call.
#[derive(Clone, Debug)]
pub enum Behavior {
    /// One result whose body is the worker's name.
    Echo,
    /// Answer with this status.
    Fail(Code),
    /// Refuse the call before starting it: this code, with the refusal
    /// marker and this reason as the status details.
    Refuse(Code, &'static str),
    /// Never answer.
    Hang,
    /// Wait for [`FakeWorker::release`], then echo.
    Hold,
    /// Send one result, then never finish the stream.
    FirstThenHang,
    /// Send one result, then wait for [`FakeWorker::release`] and finish.
    FirstThenHold,
    /// Send one result, wait for [`FakeWorker::release`], then send `count`
    /// results of `size` bytes each.
    FirstThenHoldThenBig { count: usize, size: usize },
    /// Send `count` results of `size` bytes each.
    Big { count: usize, size: usize },
    /// Wait, then answer with this status.
    SlowFail(Duration, Code),
    /// Wait, then refuse the call with the refusal marker and this reason.
    SlowRefuse(Duration, &'static str),
}

pub struct FakeState {
    pub name: String,
    behavior: Mutex<Behavior>,
    /// The metadata of every call, in arrival order.
    calls: Mutex<Vec<MetadataMap>>,
    release: Semaphore,
}

impl FakeState {
    fn new(name: &str) -> Self {
        Self {
            name: name.to_string(),
            behavior: Mutex::new(Behavior::Echo),
            calls: Mutex::new(Vec::new()),
            release: Semaphore::new(0),
        }
    }
}

type BoxStream<T> = Pin<Box<dyn Stream<Item = Result<T, Status>> + Send + 'static>>;

struct FakeService(Arc<FakeState>);

fn result(body: impl Into<Vec<u8>>) -> proto::Result {
    proto::Result { body: body.into() }
}

#[tonic::async_trait]
impl FlightService for FakeService {
    type HandshakeStream = BoxStream<HandshakeResponse>;
    type ListFlightsStream = BoxStream<FlightInfo>;
    type DoGetStream = BoxStream<FlightData>;
    type DoPutStream = BoxStream<PutResult>;
    type DoExchangeStream = BoxStream<FlightData>;
    type DoActionStream = BoxStream<proto::Result>;
    type ListActionsStream = BoxStream<ActionType>;

    async fn do_action(
        &self,
        request: Request<Action>,
    ) -> Result<Response<Self::DoActionStream>, Status> {
        let state = Arc::clone(&self.0);
        state.calls.lock().unwrap().push(request.metadata().clone());
        let behavior = state.behavior.lock().unwrap().clone();
        let name = state.name.clone();
        let stream: Self::DoActionStream = match behavior {
            Behavior::Echo => Box::pin(futures::stream::iter([Ok(result(name))])),
            Behavior::Fail(code) => return Err(Status::new(code, format!("{name} failed"))),
            Behavior::Refuse(code, reason) => {
                let mut details = REFUSAL_MARKER.to_vec();
                details.extend_from_slice(reason.as_bytes());
                return Err(Status::with_details(
                    code,
                    format!("{name} is {reason}"),
                    details.into(),
                ));
            }
            Behavior::Hang => futures::future::pending().await,
            Behavior::Hold => {
                state.release.acquire().await.unwrap().forget();
                Box::pin(futures::stream::iter([Ok(result(name))]))
            }
            Behavior::FirstThenHang => Box::pin(futures::StreamExt::chain(
                futures::stream::iter([Ok(result(name))]),
                futures::stream::pending(),
            )),
            Behavior::FirstThenHold => {
                let first = result(name);
                let rest = futures::stream::once(async move {
                    state.release.acquire().await.unwrap().forget();
                    Err::<proto::Result, Status>(Status::ok("unreachable"))
                })
                .filter_map(|_| async { None });
                Box::pin(futures::StreamExt::chain(
                    futures::stream::iter([Ok(first)]),
                    rest,
                ))
            }
            Behavior::FirstThenHoldThenBig { count, size } => {
                let first = result(name);
                let rest = futures::stream::once(async move {
                    state.release.acquire().await.unwrap().forget();
                    futures::stream::iter((0..count).map(move |_| Ok(result(vec![b'x'; size]))))
                })
                .flatten();
                Box::pin(futures::StreamExt::chain(
                    futures::stream::iter([Ok(first)]),
                    rest,
                ))
            }
            Behavior::Big { count, size } => Box::pin(futures::stream::iter(
                (0..count).map(move |_| Ok(result(vec![b'x'; size]))),
            )),
            Behavior::SlowRefuse(wait, reason) => {
                tokio::time::sleep(wait).await;
                let mut details = REFUSAL_MARKER.to_vec();
                details.extend_from_slice(reason.as_bytes());
                return Err(Status::with_details(
                    Code::Unavailable,
                    format!("{name} is {reason}"),
                    details.into(),
                ));
            }
            Behavior::SlowFail(wait, code) => {
                tokio::time::sleep(wait).await;
                return Err(Status::new(code, format!("{name} failed")));
            }
        };
        Ok(Response::new(stream))
    }

    async fn list_actions(
        &self,
        _request: Request<Empty>,
    ) -> Result<Response<Self::ListActionsStream>, Status> {
        let action = ActionType {
            r#type: "health".to_string(),
            description: self.0.name.clone(),
        };
        Ok(Response::new(Box::pin(futures::stream::iter([Ok(action)]))))
    }

    async fn handshake(
        &self,
        _r: Request<Streaming<HandshakeRequest>>,
    ) -> Result<Response<Self::HandshakeStream>, Status> {
        Err(Status::unimplemented(""))
    }
    async fn list_flights(
        &self,
        _r: Request<Criteria>,
    ) -> Result<Response<Self::ListFlightsStream>, Status> {
        Err(Status::unimplemented(""))
    }
    async fn get_flight_info(
        &self,
        _r: Request<FlightDescriptor>,
    ) -> Result<Response<FlightInfo>, Status> {
        Err(Status::unimplemented(""))
    }
    async fn poll_flight_info(
        &self,
        _r: Request<FlightDescriptor>,
    ) -> Result<Response<PollInfo>, Status> {
        Err(Status::unimplemented(""))
    }
    async fn get_schema(
        &self,
        _r: Request<FlightDescriptor>,
    ) -> Result<Response<SchemaResult>, Status> {
        Err(Status::unimplemented(""))
    }
    async fn do_get(&self, _r: Request<Ticket>) -> Result<Response<Self::DoGetStream>, Status> {
        Err(Status::unimplemented(""))
    }
    async fn do_put(
        &self,
        _r: Request<Streaming<FlightData>>,
    ) -> Result<Response<Self::DoPutStream>, Status> {
        Err(Status::unimplemented(""))
    }
    async fn do_exchange(
        &self,
        _r: Request<Streaming<FlightData>>,
    ) -> Result<Response<Self::DoExchangeStream>, Status> {
        Err(Status::unimplemented(""))
    }
}

/// A fake worker serving Flight on a loopback port.
pub struct FakeWorker {
    pub state: Arc<FakeState>,
    pub url: String,
    shutdown: CancellationToken,
}

impl FakeWorker {
    pub async fn start(name: &str) -> Self {
        Self::start_with_tls(name, None).await
    }

    /// A worker that serves TLS with `tls`, or plaintext with `None`. The URL
    /// stays `http://`, as discovery names workers.
    pub async fn start_with_tls(name: &str, tls: Option<ServerTlsConfig>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let state = Arc::new(FakeState::new(name));
        let shutdown = CancellationToken::new();
        let service = FakeService(Arc::clone(&state));
        let token = shutdown.clone();
        let mut server = Server::builder();
        if let Some(tls) = tls {
            server = server.tls_config(tls).unwrap();
        }
        tokio::spawn(async move {
            server
                .add_service(FlightServiceServer::new(service))
                .serve_with_incoming_shutdown(
                    TcpListenerStream::new(listener),
                    token.cancelled_owned(),
                )
                .await
                .unwrap();
        });
        Self {
            state,
            url: format!("http://{addr}"),
            shutdown,
        }
    }

    pub fn id(&self) -> WorkerId {
        WorkerId::from(self.url.as_str())
    }

    pub fn set(&self, behavior: Behavior) {
        *self.state.behavior.lock().unwrap() = behavior;
    }

    /// Let `n` held calls answer.
    pub fn release(&self, n: usize) {
        self.state.release.add_permits(n);
    }

    pub fn calls(&self) -> Vec<MetadataMap> {
        self.state.calls.lock().unwrap().clone()
    }

    pub fn call_count(&self) -> usize {
        self.state.calls.lock().unwrap().len()
    }
}

impl Drop for FakeWorker {
    fn drop(&mut self) {
        self.shutdown.cancel();
    }
}

/// A fake worker behind a TCP proxy. [`CrashableWorker::crash`] cuts every
/// connection and stops listening, as when the worker process dies with a
/// call in flight.
pub struct CrashableWorker {
    pub worker: FakeWorker,
    /// The proxy's URL, the one the router dials.
    pub url: String,
    crashed: CancellationToken,
}

impl CrashableWorker {
    pub async fn start(name: &str) -> Self {
        let worker = FakeWorker::start(name).await;
        let upstream = worker.url.trim_start_matches("http://").to_string();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let crashed = CancellationToken::new();
        let token = crashed.clone();
        tokio::spawn(async move {
            loop {
                let (mut inbound, _) = tokio::select! {
                    accepted = listener.accept() => accepted.unwrap(),
                    () = token.cancelled() => return,
                };
                let upstream = upstream.clone();
                let token = token.clone();
                tokio::spawn(async move {
                    let mut outbound = tokio::net::TcpStream::connect(upstream).await.unwrap();
                    tokio::select! {
                        _ = tokio::io::copy_bidirectional(&mut inbound, &mut outbound) => {}
                        () = token.cancelled() => {}
                    }
                });
            }
        });
        Self {
            worker,
            url,
            crashed,
        }
    }

    pub fn id(&self) -> WorkerId {
        WorkerId::from(self.url.as_str())
    }

    pub fn crash(&self) {
        self.crashed.cancel();
    }
}

impl Drop for CrashableWorker {
    fn drop(&mut self) {
        self.crashed.cancel();
    }
}

/// A probe whose answer the test sets per worker. Workers pass unless
/// marked as failing.
#[derive(Default)]
pub struct FakeProbe {
    failing: Mutex<HashSet<String>>,
}

impl FakeProbe {
    pub fn set_failing(&self, worker: &str, failing: bool) {
        let mut set = self.failing.lock().unwrap();
        if failing {
            set.insert(worker.to_string());
        } else {
            set.remove(worker);
        }
    }
}

impl HealthProbe for FakeProbe {
    fn probe<'a>(&'a self, worker: &'a str) -> BoxFuture<'a, bool> {
        let ok = !self.failing.lock().unwrap().contains(worker);
        Box::pin(async move { ok })
    }
}

pub fn health_config() -> HealthConfig {
    HealthConfig {
        probe_interval: Duration::from_millis(50),
        dead_declaration: Duration::from_secs(1),
        passive_window: Duration::from_secs(5),
        passive_error_threshold: 0.5,
        passive_min_samples: 3,
        degraded_hold: Duration::from_millis(50),
        min_state_duration: Duration::ZERO,
        probe_failure_threshold: 2,
        drain_timeout: Duration::from_secs(5),
    }
}

/// A router serving on a loopback port, with a client to it.
pub struct Harness {
    pub client: FlightServiceClient<Channel>,
    pub pool: Arc<WorkerPool>,
    pub registry: Arc<WorkerRegistry>,
    pub probe: Arc<FakeProbe>,
    shutdown: CancellationToken,
}

/// How a test's router differs from the default.
pub struct Options {
    pub settings: RouterSettings,
    pub health: HealthConfig,
    /// Run the registry's active probes. Off, only call outcomes move a
    /// worker's health, so the test controls every transition.
    pub probing: bool,
    pub customize: Box<dyn FnOnce(ConnectorRouter) -> ConnectorRouter>,
    /// TLS of the router's listener, and the client TLS the test client uses.
    pub server_tls: Option<(Arc<RustlsServerConfig>, ClientTlsConfig)>,
    /// TLS from the router to the workers.
    pub worker_tls: Option<ClientTlsConfig>,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            settings: RouterSettings::default(),
            health: health_config(),
            probing: false,
            customize: Box::new(|router| router),
            server_tls: None,
            worker_tls: None,
        }
    }
}

impl Harness {
    pub async fn start(workers: &[&FakeWorker]) -> Self {
        Self::start_with(workers, Options::default()).await
    }

    pub async fn start_with(workers: &[&FakeWorker], options: Options) -> Self {
        let probe = Arc::new(FakeProbe::default());
        let registry = Arc::new(WorkerRegistry::new(
            &[],
            RegistrySettings::new(options.health, "test_router").with_probe(probe.clone()),
        ));
        let backends = Arc::new(Backends::new(ChannelSettings {
            tls: options.worker_tls,
            ..ChannelSettings::default()
        }));
        let pool = Arc::new(WorkerPool::with_router(
            Arc::clone(&registry),
            backends,
            NonZeroU64::new(4).unwrap(),
            Router::with_seed(RoutingStrategy::P2c, 7),
        ));
        let shutdown = CancellationToken::new();
        if options.probing {
            Arc::clone(&registry).start_probing(shutdown.clone());
        }

        let harness_pool = Arc::clone(&pool);
        let router = (options.customize)(ConnectorRouter::new(Arc::clone(&pool), options.settings));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr: SocketAddr = listener.local_addr().unwrap();
        let token = shutdown.clone();
        let (server_tls, client_tls) = options.server_tls.unzip();
        tokio::spawn(async move {
            let server = Server::builder().add_service(router.into_server());
            match server_tls {
                Some(config) => {
                    let incoming =
                        tls::incoming(listener, config, HandshakeLimits::default(), token.clone());
                    server
                        .serve_with_incoming_shutdown(incoming, token.cancelled_owned())
                        .await
                }
                None => {
                    server
                        .serve_with_incoming_shutdown(
                            TcpListenerStream::new(listener),
                            token.cancelled_owned(),
                        )
                        .await
                }
            }
            .unwrap();
        });
        let endpoint = match client_tls {
            Some(tls) => Endpoint::from_shared(format!("https://localhost:{}", addr.port()))
                .unwrap()
                .tls_config(tls)
                .unwrap(),
            None => Endpoint::from_shared(format!("http://{addr}")).unwrap(),
        };
        let client = FlightServiceClient::new(endpoint.connect().await.unwrap())
            .max_decoding_message_size(32 * 1024 * 1024)
            .max_encoding_message_size(32 * 1024 * 1024);

        let harness = Self {
            client,
            pool: harness_pool,
            registry,
            probe,
            shutdown,
        };
        harness.set_members(workers);
        harness
    }

    /// Reconcile membership the way EndpointSlice discovery does.
    pub fn set_members(&self, workers: &[&FakeWorker]) {
        let desired: HashSet<WorkerId> = workers.iter().map(|w| w.id()).collect();
        reconcile_membership(&self.registry, &desired);
    }

    pub fn set_members_and_urls(&self, workers: &[&FakeWorker], urls: &[&str]) {
        let desired: HashSet<WorkerId> = workers
            .iter()
            .map(|w| w.id())
            .chain(urls.iter().map(|u| WorkerId::from(*u)))
            .collect();
        reconcile_membership(&self.registry, &desired);
    }

    pub fn set_member_urls(&self, urls: &[&str]) {
        let desired: HashSet<WorkerId> = urls.iter().map(|u| WorkerId::from(*u)).collect();
        reconcile_membership(&self.registry, &desired);
    }

    /// A `DoAction` call of [`DEFAULT_ACTION`] with the headers a Django
    /// caller sends.
    pub fn action(&self, body: Vec<u8>) -> Request<Action> {
        let mut request = Request::new(Action {
            r#type: DEFAULT_ACTION.to_string(),
            body,
        });
        let md = request.metadata_mut();
        md.insert("authorization", "Bearer service-token".parse().unwrap());
        md.insert("x-connector-action", DEFAULT_ACTION.parse().unwrap());
        md.insert("x-connector-idempotent", "true".parse().unwrap());
        md.insert("x-request-id", "req-123".parse().unwrap());
        request
    }

    /// Make a call and collect the bodies of its results, as UTF-8 text.
    pub async fn call(&self, request: Request<Action>) -> Result<Vec<String>, Status> {
        let mut client = self.client.clone();
        let mut stream = client.do_action(request).await?.into_inner();
        let mut bodies = Vec::new();
        while let Some(item) = stream.message().await? {
            bodies.push(String::from_utf8_lossy(&item.body).to_string());
        }
        Ok(bodies)
    }

    /// The name of the worker that served a plain call.
    pub async fn served_by(&self) -> String {
        let bodies = self.call(self.action(body())).await.unwrap();
        bodies.into_iter().next().unwrap()
    }
}

impl Drop for Harness {
    fn drop(&mut self) {
        self.shutdown.cancel();
    }
}

/// Poll `condition` until it holds or `within` passes; returns whether it held.
pub async fn eventually(within: Duration, mut condition: impl FnMut() -> bool) -> bool {
    let deadline = tokio::time::Instant::now() + within;
    loop {
        if condition() {
            return true;
        }
        if tokio::time::Instant::now() >= deadline {
            return false;
        }
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

/// A throwaway CA that issues certificates for one test, so no key is
/// committed.
pub struct TestPki {
    ca_pem: String,
    issuer: rcgen::Issuer<'static, rcgen::KeyPair>,
}

impl TestPki {
    pub fn new() -> Self {
        // tonic builds its rustls configs with the process default provider.
        // An error only means a provider is installed already.
        rustls::crypto::ring::default_provider()
            .install_default()
            .ok();
        let mut params = rcgen::CertificateParams::new(Vec::<String>::new()).unwrap();
        params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Unconstrained);
        params.key_usages = vec![
            rcgen::KeyUsagePurpose::KeyCertSign,
            rcgen::KeyUsagePurpose::CrlSign,
        ];
        let key = rcgen::KeyPair::generate().unwrap();
        let ca_pem = params.self_signed(&key).unwrap().pem();
        Self {
            ca_pem,
            issuer: rcgen::Issuer::new(params, key),
        }
    }

    /// A PEM certificate and key for `name`, signed by this CA.
    pub fn pem_pair(&self, name: &str) -> (String, String) {
        let key = rcgen::KeyPair::generate().unwrap();
        let cert = rcgen::CertificateParams::new(vec![name.to_string()])
            .unwrap()
            .signed_by(&key, &self.issuer)
            .unwrap();
        (cert.pem(), key.serialize_pem())
    }

    /// tonic's server TLS, for a fake worker.
    pub fn server(&self, name: &str) -> ServerTlsConfig {
        let (cert, key) = self.pem_pair(name);
        ServerTlsConfig::new().identity(Identity::from_pem(cert, key))
    }

    /// The router's own TLS listener config.
    pub fn router_server(&self, name: &str) -> Arc<RustlsServerConfig> {
        let (cert, key) = self.pem_pair(name);
        tls::server_config(cert.as_bytes(), key.as_bytes()).unwrap()
    }

    /// A client that trusts this CA and expects the name `name`.
    pub fn client(&self, name: &str) -> ClientTlsConfig {
        ClientTlsConfig::new()
            .ca_certificate(Certificate::from_pem(&self.ca_pem))
            .domain_name(name.to_string())
    }
}

/// The key of the token gate that [`token_gate`] builds.
pub const TOKEN_KEY: &str = "router-test-key";

/// A token for `claims`, signed with [`TOKEN_KEY`].
pub fn sign(claims: &serde_json::Value) -> String {
    jsonwebtoken::encode(
        &jsonwebtoken::Header::new(jsonwebtoken::Algorithm::HS256),
        claims,
        &jsonwebtoken::EncodingKey::from_secret(TOKEN_KEY.as_bytes()),
    )
    .unwrap()
}

/// A `DoAction` call of `action` with `body` for team 7, with the headers
/// and the signed token that Django sends.
pub fn signed_action(action: &str, body: &[u8]) -> Request<Action> {
    let token = sign(&serde_json::json!({
        "team_id": 7,
        "action": action,
        "request_id": "req-123",
        "body_sha256": body_sha256(body),
        "exp": unix_now() as i64 + 60,
        "aud": "posthog:connector_gateway",
    }));
    let mut request = Request::new(Action {
        r#type: action.to_string(),
        body: body.to_vec(),
    });
    let md = request.metadata_mut();
    md.insert("authorization", format!("Bearer {token}").parse().unwrap());
    md.insert("x-connector-action", action.parse().unwrap());
    md.insert("x-request-id", "req-123".parse().unwrap());
    request
}

/// The production gate, with [`TOKEN_KEY`] and the team caps in `limits`.
pub fn token_gate(limits: Arc<TeamLimits>) -> Arc<dyn CallGate> {
    let keys = SigningKeys::new([TOKEN_KEY.to_string()]);
    Arc::new(TokenGate::new(TokenVerifier::new(&keys), limits))
}

/// Team caps that no test reaches.
pub fn no_team_caps() -> Arc<TeamLimits> {
    Arc::new(TeamLimits::new(1000, &TeamCapOverrides::default(), 1))
}

impl Harness {
    /// A router with the production gate and no reachable team caps.
    pub async fn start_with_token_gate(workers: &[&FakeWorker]) -> Self {
        let gate = token_gate(no_team_caps());
        let options = Options {
            customize: Box::new(move |router| router.with_gate(gate)),
            ..Options::default()
        };
        Self::start_with(workers, options).await
    }
}
