use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use futures::future::{join_all, BoxFuture};
use futures::FutureExt;
use metrics::{counter, gauge};
use redis::aio::{ConnectionLike, MultiplexedConnection};
use redis::{
    AsyncConnectionConfig, Client, Cmd, ConnectionAddr, ConnectionInfo, Pipeline, RedisFuture,
    Value,
};
use tokio::sync::Mutex;

use crate::pipeline::QuotaLimiting;
use crate::rate_limiter::Clock;

use super::config::{QuotaCopyReadMode, RedisTarget};
use super::lazy_loader::{LazyLoader, LazyLoaderOptions};

/// The port, password and TLS options win over the URL, as ioredis merges its options last.
pub fn connection_info(target: &RedisTarget) -> anyhow::Result<ConnectionInfo> {
    use redis::IntoConnectionInfo;
    let url = if target.url_or_host.contains("://") {
        target.url_or_host.clone()
    } else {
        format!("redis://{}", target.url_or_host)
    };
    let mut info = url.as_str().into_connection_info()?;
    let (host, port) = match &info.addr {
        ConnectionAddr::Tcp(h, p)
        | ConnectionAddr::TcpTls {
            host: h, port: p, ..
        } => (h.clone(), *p),
        other => anyhow::bail!("unsupported Redis address {other:?}"),
    };
    let port = target.port.unwrap_or(port);
    let tls = target.tls || matches!(info.addr, ConnectionAddr::TcpTls { .. });
    info.addr = if tls {
        ConnectionAddr::TcpTls {
            host,
            port,
            insecure: false,
            tls_params: None,
        }
    } else {
        ConnectionAddr::Tcp(host, port)
    };
    if let Some(password) = &target.password {
        info.redis.password = Some(password.clone());
    }
    Ok(info)
}

#[derive(Clone)]
pub struct ReconnectingRedis {
    client: Client,
    conn: Arc<Mutex<Option<MultiplexedConnection>>>,
}

impl ReconnectingRedis {
    pub fn new(info: ConnectionInfo) -> anyhow::Result<Self> {
        Ok(Self {
            client: Client::open(info)?,
            conn: Arc::new(Mutex::new(None)),
        })
    }

    /// The flag is true when the connection was cached, so a dropped one is worth one retry.
    async fn connection(&self) -> redis::RedisResult<(MultiplexedConnection, bool)> {
        let mut guard = self.conn.lock().await;
        if let Some(c) = guard.as_ref() {
            return Ok((c.clone(), true));
        }
        let config = AsyncConnectionConfig::new()
            .set_connection_timeout(Duration::from_secs(5))
            .set_response_timeout(Duration::from_secs(5));
        let c = self
            .client
            .get_multiplexed_async_connection_with_config(&config)
            .await?;
        *guard = Some(c.clone());
        Ok((c, false))
    }

    async fn on_error(&self, error: &redis::RedisError) {
        if error.is_io_error()
            || error.is_connection_dropped()
            || error.is_timeout()
            || error.is_unrecoverable_error()
        {
            *self.conn.lock().await = None;
        }
    }

    /// A Redis restart leaves the cached connection dead, so its next request fails. Like ioredis, send it again on a new connection.
    async fn request<T, F, Fut>(&self, send: F) -> redis::RedisResult<T>
    where
        F: Fn(MultiplexedConnection) -> Fut,
        Fut: std::future::Future<Output = redis::RedisResult<T>>,
    {
        let (c, cached) = self.connection().await?;
        let result = send(c).await;
        let Err(e) = &result else {
            return result;
        };
        self.on_error(e).await;
        if !cached || e.is_timeout() || !e.is_connection_dropped() {
            return result;
        }
        counter!("logs_redis_reconnect_retries_total").increment(1);
        let (c, _) = self.connection().await?;
        let result = send(c).await;
        if let Err(e) = &result {
            self.on_error(e).await;
        }
        result
    }
}

impl ConnectionLike for ReconnectingRedis {
    fn req_packed_command<'a>(&'a mut self, cmd: &'a Cmd) -> RedisFuture<'a, Value> {
        async move {
            self.request(|mut c| async move { c.req_packed_command(cmd).await })
                .await
        }
        .boxed()
    }

    fn req_packed_commands<'a>(
        &'a mut self,
        cmd: &'a Pipeline,
        offset: usize,
        count: usize,
    ) -> RedisFuture<'a, Vec<Value>> {
        async move {
            self.request(|mut c| async move { c.req_packed_commands(cmd, offset, count).await })
                .await
        }
        .boxed()
    }

    fn get_db(&self) -> i64 {
        0
    }
}

pub const QUOTA_LIMITER_CACHE_KEY: &str = "@posthog/quota-limits/";

pub const QUOTA_LIMITING_COPY_TIMEOUT: Duration = Duration::from_millis(250);

/// Shared, so a cache hit clones a pointer instead of every limited token.
type LimitedTokens = Arc<HashMap<String, f64>>;

type Connect<C> = Arc<dyn Fn() -> BoxFuture<'static, redis::RedisResult<C>> + Send + Sync>;

async fn read_limited_tokens<R: ConnectionLike + Send>(
    redis: &mut R,
    resource: &str,
    now_seconds: f64,
) -> redis::RedisResult<HashMap<String, f64>> {
    let key = format!("{QUOTA_LIMITER_CACHE_KEY}{resource}");
    let pairs: Vec<(String, String)> = redis::cmd("ZRANGEBYSCORE")
        .arg(&key)
        .arg(crate::js::number_to_string(now_seconds))
        .arg("+inf")
        .arg("WITHSCORES")
        .query_async(redis)
        .await?;
    Ok(pairs
        .into_iter()
        .filter(|(token, score)| !token.is_empty() && !score.is_empty())
        .map(|(token, score)| {
            let ms = (crate::metric_rules::js_parse_float(&crate::js::JsString::from(score))
                * 1000.0)
                .floor();
            (token, ms)
        })
        .collect())
}

#[derive(Clone, Copy)]
enum CopyReadError {
    Timeout,
    NotConnected,
    Other,
}

impl CopyReadError {
    fn label(self) -> &'static str {
        match self {
            CopyReadError::Timeout => "timeout",
            CopyReadError::NotConnected => "not_connected",
            CopyReadError::Other => "other",
        }
    }

    fn of_command(error: &redis::RedisError) -> Self {
        if error.is_timeout() {
            CopyReadError::Timeout
        } else if error.is_io_error() {
            CopyReadError::NotConnected
        } else {
            CopyReadError::Other
        }
    }
}

struct CopyReadFailure {
    kind: CopyReadError,
    message: String,
}

/// The quota limits copy. Unlike `ReconnectingRedis`, it never retries, and any error drops the connection, as Node destroys the client.
pub struct QuotaCopyRedis<C> {
    connect: Connect<C>,
    conn: Arc<Mutex<Option<C>>>,
}

impl<C> Clone for QuotaCopyRedis<C> {
    fn clone(&self) -> Self {
        Self {
            connect: self.connect.clone(),
            conn: self.conn.clone(),
        }
    }
}

impl QuotaCopyRedis<MultiplexedConnection> {
    pub fn new(client: Client) -> Self {
        Self::with_connect(Arc::new(move || {
            let client = client.clone();
            async move {
                let config = AsyncConnectionConfig::new()
                    .set_connection_timeout(QUOTA_LIMITING_COPY_TIMEOUT)
                    .set_response_timeout(QUOTA_LIMITING_COPY_TIMEOUT);
                client
                    .get_multiplexed_async_connection_with_config(&config)
                    .await
            }
            .boxed()
        }))
    }
}

impl<C: ConnectionLike + Clone + Send + 'static> QuotaCopyRedis<C> {
    fn with_connect(connect: Connect<C>) -> Self {
        Self {
            connect,
            conn: Arc::new(Mutex::new(None)),
        }
    }

    async fn connection(&self) -> redis::RedisResult<C> {
        let mut cached = self.conn.lock().await;
        if let Some(conn) = cached.as_ref() {
            return Ok(conn.clone());
        }
        let conn = (self.connect)().await?;
        *cached = Some(conn.clone());
        Ok(conn)
    }

    /// The bound on the connect also covers the wait for another read's connect, as Node's pool acquire timeout does.
    async fn read(
        &self,
        resource: &str,
        now_seconds: f64,
    ) -> Result<HashMap<String, f64>, CopyReadFailure> {
        let mut conn =
            match tokio::time::timeout(QUOTA_LIMITING_COPY_TIMEOUT, self.connection()).await {
                Ok(Ok(conn)) => conn,
                Ok(Err(error)) => {
                    return Err(CopyReadFailure {
                        kind: CopyReadError::NotConnected,
                        message: error.to_string(),
                    })
                }
                Err(_) => {
                    return Err(CopyReadFailure {
                        kind: CopyReadError::NotConnected,
                        message: "Connect timed out".to_string(),
                    })
                }
            };
        let reply = tokio::time::timeout(
            QUOTA_LIMITING_COPY_TIMEOUT,
            read_limited_tokens(&mut conn, resource, now_seconds),
        )
        .await;
        let failure = match reply {
            Ok(Ok(tokens)) => return Ok(tokens),
            Ok(Err(error)) => CopyReadFailure {
                kind: CopyReadError::of_command(&error),
                message: error.to_string(),
            },
            Err(_) => CopyReadFailure {
                kind: CopyReadError::Timeout,
                message: "Command timed out".to_string(),
            },
        };
        *self.conn.lock().await = None;
        Err(failure)
    }
}

pub struct QuotaLimitingCopy<C> {
    pub mode: QuotaCopyReadMode,
    pub redis: QuotaCopyRedis<C>,
}

struct QuotaLimitsReader<S, C> {
    shared: S,
    copy: Option<QuotaLimitingCopy<C>>,
    clock: Clock,
    last_good_copy_tokens: std::sync::Mutex<HashMap<String, LimitedTokens>>,
    shadow_reads_in_flight: std::sync::Mutex<HashSet<String>>,
}

impl<S, C> QuotaLimitsReader<S, C>
where
    S: ConnectionLike + Clone + Send + Sync + 'static,
    C: ConnectionLike + Clone + Send + Sync + 'static,
{
    async fn load(
        self: Arc<Self>,
        resources: Vec<String>,
    ) -> HashMap<String, Option<LimitedTokens>> {
        match &self.copy {
            Some(copy) if copy.mode == QuotaCopyReadMode::Live => {
                self.load_from_copy(&copy.redis, resources).await
            }
            _ => self.load_from_shared(resources).await,
        }
    }

    async fn load_from_shared(
        self: &Arc<Self>,
        resources: Vec<String>,
    ) -> HashMap<String, Option<LimitedTokens>> {
        let shadow_copy = match &self.copy {
            Some(copy) if copy.mode == QuotaCopyReadMode::Shadow => Some(&copy.redis),
            _ => None,
        };
        let now_seconds = (self.clock)() / 1000.0;
        let mut redis = self.shared.clone();
        let mut out = HashMap::new();
        for resource in resources {
            let tokens = match read_limited_tokens(&mut redis, &resource, now_seconds).await {
                Ok(tokens) => {
                    let tokens = Arc::new(tokens);
                    if let Some(copy) = shadow_copy {
                        self.spawn_shadow_comparison(
                            copy.clone(),
                            resource.clone(),
                            tokens.clone(),
                        );
                    }
                    tokens
                }
                Err(error) => {
                    tracing::error!(resource, error = %error, "[QuotaLimiting] Error loading limited tokens from Redis");
                    Arc::default()
                }
            };
            out.insert(resource, Some(tokens));
        }
        out
    }

    async fn load_from_copy(
        &self,
        copy: &QuotaCopyRedis<C>,
        resources: Vec<String>,
    ) -> HashMap<String, Option<LimitedTokens>> {
        let reads = resources.into_iter().map(|resource| async move {
            let copy_tokens = self.read_copy_tokens(copy, &resource).await;
            let mut last_good = self.last_good_copy_tokens.lock().unwrap();
            let tokens = match copy_tokens {
                Some(tokens) => {
                    last_good.insert(resource.clone(), tokens.clone());
                    tokens
                }
                None => last_good.get(&resource).cloned().unwrap_or_default(),
            };
            (resource, Some(tokens))
        });
        join_all(reads).await.into_iter().collect()
    }

    fn spawn_shadow_comparison(
        self: &Arc<Self>,
        copy: QuotaCopyRedis<C>,
        resource: String,
        shared_tokens: LimitedTokens,
    ) {
        if !self
            .shadow_reads_in_flight
            .lock()
            .unwrap()
            .insert(resource.clone())
        {
            return;
        }
        let reader = self.clone();
        tokio::spawn(async move {
            let result = match reader.read_copy_tokens(&copy, &resource).await {
                None => "error",
                Some(copy_tokens) => {
                    let now = (reader.clock)();
                    if tokens_limited_at(&shared_tokens, now)
                        == tokens_limited_at(&copy_tokens, now)
                    {
                        "match"
                    } else {
                        "mismatch"
                    }
                }
            };
            counter!("quota_limiting_shadow_comparisons_total", "resource" => Arc::<str>::from(resource.as_str()), "result" => result)
                .increment(1);
            reader
                .shadow_reads_in_flight
                .lock()
                .unwrap()
                .remove(&resource);
        });
    }

    async fn read_copy_tokens(
        &self,
        copy: &QuotaCopyRedis<C>,
        resource: &str,
    ) -> Option<LimitedTokens> {
        let label: Arc<str> = Arc::from(resource);
        match copy.read(resource, (self.clock)() / 1000.0).await {
            Ok(tokens) => {
                counter!("quota_limiting_copy_reads_total", "resource" => label.clone(), "result" => "success", "error" => "none")
                    .increment(1);
                gauge!("quota_limiting_copy_last_success_timestamp_seconds", "resource" => label)
                    .set((self.clock)() / 1000.0);
                Some(Arc::new(tokens))
            }
            Err(failure) => {
                counter!("quota_limiting_copy_reads_total", "resource" => label, "result" => "failure", "error" => failure.kind.label())
                    .increment(1);
                tracing::warn!(resource, error = %failure.message, "[QuotaLimiting] Error loading limited tokens from the copy cache");
                None
            }
        }
    }
}

fn tokens_limited_at(tokens: &HashMap<String, f64>, now: f64) -> HashSet<&str> {
    tokens
        .iter()
        .filter(|(_, limited_until)| **limited_until > now)
        .map(|(token, _)| token.as_str())
        .collect()
}

/// Cached for an hour and refreshed in the background after a minute. A shared Redis error reads as no limited tokens.
/// In `live` mode the copy is read instead, and a failed copy read keeps that resource's last good set.
pub struct RedisQuotaLimiting {
    loader: LazyLoader<LimitedTokens>,
    clock: Clock,
}

impl RedisQuotaLimiting {
    pub fn new<S, C>(shared: S, copy: Option<QuotaLimitingCopy<C>>, clock: Clock) -> Self
    where
        S: ConnectionLike + Clone + Send + Sync + 'static,
        C: ConnectionLike + Clone + Send + Sync + 'static,
    {
        let mut options = LazyLoaderOptions::new("quota_limited_tokens", Duration::from_secs(3600));
        options.background_age = Some(Duration::from_secs(60));
        let reader = Arc::new(QuotaLimitsReader {
            shared,
            copy,
            clock: clock.clone(),
            last_good_copy_tokens: Default::default(),
            shadow_reads_in_flight: Default::default(),
        });
        let loader = LazyLoader::new(
            options,
            Arc::new(move |resources: Vec<String>| {
                let reader = reader.clone();
                async move { Ok(reader.load(resources).await) }.boxed()
            }),
        );
        Self { loader, clock }
    }
}

#[async_trait]
impl QuotaLimiting for RedisQuotaLimiting {
    async fn is_team_token_quota_limited(
        &self,
        token: &str,
        resource: &str,
    ) -> anyhow::Result<bool> {
        let now = (self.clock)();
        let limited = self.loader.get(resource).await?;
        Ok(limited
            .and_then(|m| m.get(token).copied())
            .is_some_and(|until| until != 0.0 && !until.is_nan() && until > now))
    }
}

#[cfg(test)]
mod tests {
    use std::future::Future;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

    use super::*;
    use crate::service::consumer_telemetry::render_metrics_of;

    const RESOURCE: &str = "logs_mb_ingested";
    const LIMITED_TOKEN: &str = "phc_limited";
    const OTHER_TOKEN: &str = "phc_other";
    const NOW_MS: f64 = 1_800_000_000_000.0;

    type Reply = fn() -> redis::RedisResult<Value>;

    #[derive(Default)]
    struct FakeQuotaStore {
        sorted_sets: std::sync::Mutex<HashMap<String, HashMap<String, f64>>>,
        failed_reply: std::sync::Mutex<Option<Reply>>,
        reads: AtomicUsize,
        connects: AtomicUsize,
        never_connects: AtomicBool,
        held_reads: Arc<tokio::sync::RwLock<()>>,
        open_connections: Arc<()>,
    }

    #[derive(Clone)]
    struct FakeConnection {
        store: Arc<FakeQuotaStore>,
        _open: Arc<()>,
    }

    fn connection_closed() -> redis::RedisResult<Value> {
        Err(std::io::Error::from(std::io::ErrorKind::BrokenPipe).into())
    }

    fn wrong_type() -> redis::RedisResult<Value> {
        redis::parse_redis_value(
            b"-WRONGTYPE Operation against a key holding the wrong kind of value\r\n",
        )
    }

    impl FakeQuotaStore {
        fn limit(&self, token: &str) {
            // Django stores the end of the limit in seconds.
            let until_seconds = ((NOW_MS + 3_600_000.0) / 1000.0).floor();
            self.sorted_sets
                .lock()
                .unwrap()
                .entry(format!("{QUOTA_LIMITER_CACHE_KEY}{RESOURCE}"))
                .or_default()
                .insert(token.to_string(), until_seconds);
        }

        fn fail_reads(&self, reply: Reply) {
            *self.failed_reply.lock().unwrap() = Some(reply);
        }

        fn connection(self: &Arc<Self>) -> FakeConnection {
            FakeConnection {
                store: self.clone(),
                _open: self.open_connections.clone(),
            }
        }

        fn copy_redis(self: &Arc<Self>) -> QuotaCopyRedis<FakeConnection> {
            let store = self.clone();
            QuotaCopyRedis::with_connect(Arc::new(move || {
                let store = store.clone();
                async move {
                    store.connects.fetch_add(1, Ordering::SeqCst);
                    if store.never_connects.load(Ordering::SeqCst) {
                        futures::future::pending::<()>().await;
                    }
                    Ok(store.connection())
                }
                .boxed()
            }))
        }

        fn open_connections(&self) -> usize {
            Arc::strong_count(&self.open_connections) - 1
        }

        async fn zrangebyscore(&self, cmd: &Cmd) -> redis::RedisResult<Value> {
            self.reads.fetch_add(1, Ordering::SeqCst);
            let _held = self.held_reads.read().await;
            if let Some(reply) = *self.failed_reply.lock().unwrap() {
                return reply();
            }
            let args: Vec<String> = cmd
                .args_iter()
                .map(|arg| match arg {
                    redis::Arg::Simple(bytes) => String::from_utf8_lossy(bytes).into_owned(),
                    redis::Arg::Cursor => String::new(),
                })
                .collect();
            let min_score: f64 = args[2].parse().unwrap();
            let sets = self.sorted_sets.lock().unwrap();
            let members = sets
                .get(&args[1])
                .into_iter()
                .flatten()
                .filter(|(_, score)| **score >= min_score)
                .flat_map(|(member, score)| {
                    [
                        Value::BulkString(member.clone().into_bytes()),
                        Value::BulkString(score.to_string().into_bytes()),
                    ]
                })
                .collect();
            Ok(Value::Array(members))
        }
    }

    impl ConnectionLike for FakeConnection {
        fn req_packed_command<'a>(&'a mut self, cmd: &'a Cmd) -> RedisFuture<'a, Value> {
            async move { self.store.zrangebyscore(cmd).await }.boxed()
        }

        fn req_packed_commands<'a>(
            &'a mut self,
            _pipeline: &'a Pipeline,
            _offset: usize,
            _count: usize,
        ) -> RedisFuture<'a, Vec<Value>> {
            unimplemented!("quota limits are read without a pipeline")
        }

        fn get_db(&self) -> i64 {
            0
        }
    }

    fn stores() -> (Arc<FakeQuotaStore>, Arc<FakeQuotaStore>) {
        let shared = Arc::new(FakeQuotaStore::default());
        let copy = Arc::new(FakeQuotaStore::default());
        shared.limit(LIMITED_TOKEN);
        copy.limit(LIMITED_TOKEN);
        (shared, copy)
    }

    fn quota_limiting(
        shared: &Arc<FakeQuotaStore>,
        copy: &Arc<FakeQuotaStore>,
        mode: QuotaCopyReadMode,
    ) -> RedisQuotaLimiting {
        RedisQuotaLimiting::new(
            shared.connection(),
            Some(QuotaLimitingCopy {
                mode,
                redis: copy.copy_redis(),
            }),
            Arc::new(|| NOW_MS),
        )
    }

    /// Runs `test` on a paused clock, and returns its output with the metrics it recorded.
    fn run_paused<T>(test: impl Future<Output = T>) -> (T, String) {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .start_paused(true)
            .build()
            .unwrap();
        let mut output = None;
        let rendered = render_metrics_of(|| {
            output = Some(runtime.block_on(async {
                tokio::time::timeout(Duration::from_secs(60), test)
                    .await
                    .expect("the test hung")
            }));
        });
        (output.unwrap(), rendered)
    }

    fn series<'a>(rendered: &'a str, metric: &str) -> Vec<&'a str> {
        let prefix = format!("{metric}{{");
        let mut lines: Vec<&str> = rendered
            .lines()
            .filter(|line| line.starts_with(&prefix))
            .collect();
        lines.sort();
        lines
    }

    #[test]
    fn live_keeps_the_last_good_copy_set_and_drops_the_connection_after_a_failure() {
        struct Case {
            first_read: Option<Reply>,
            refresh: Reply,
            limited: bool,
            copy_reads: Vec<&'static str>,
            last_success: Vec<&'static str>,
            connects: usize,
        }
        let cases = [
            Case {
                first_read: None,
                refresh: wrong_type,
                limited: true,
                copy_reads: vec![
                    r#"quota_limiting_copy_reads_total{resource="logs_mb_ingested",result="failure",error="other"} 1"#,
                    r#"quota_limiting_copy_reads_total{resource="logs_mb_ingested",result="success",error="none"} 1"#,
                ],
                last_success: vec![
                    r#"quota_limiting_copy_last_success_timestamp_seconds{resource="logs_mb_ingested"} 1800000000"#,
                ],
                connects: 1,
            },
            Case {
                first_read: Some(connection_closed),
                refresh: connection_closed,
                limited: false,
                copy_reads: vec![
                    r#"quota_limiting_copy_reads_total{resource="logs_mb_ingested",result="failure",error="not_connected"} 2"#,
                ],
                last_success: vec![],
                connects: 2,
            },
        ];
        for case in cases {
            let (shared, copy) = stores();
            let ((limited, open_connections), rendered) = run_paused(async {
                let quota = quota_limiting(&shared, &copy, QuotaCopyReadMode::Live);
                if let Some(reply) = case.first_read {
                    copy.fail_reads(reply);
                }
                quota
                    .is_team_token_quota_limited(LIMITED_TOKEN, RESOURCE)
                    .await
                    .unwrap();
                copy.fail_reads(case.refresh);
                quota.loader.mark_for_refresh(&[RESOURCE.to_string()]);
                let limited = quota
                    .is_team_token_quota_limited(LIMITED_TOKEN, RESOURCE)
                    .await
                    .unwrap();
                (limited, copy.open_connections())
            });
            assert_eq!(
                (
                    limited,
                    shared.reads.load(Ordering::SeqCst),
                    series(&rendered, "quota_limiting_copy_reads_total"),
                    series(
                        &rendered,
                        "quota_limiting_copy_last_success_timestamp_seconds"
                    ),
                    copy.connects.load(Ordering::SeqCst),
                    open_connections,
                ),
                (
                    case.limited,
                    0,
                    case.copy_reads,
                    case.last_success,
                    case.connects,
                    0
                )
            );
        }
    }

    #[test]
    fn live_answers_within_the_bound_when_the_copy_hangs() {
        for (copy_state, never_connects, copy_read) in [
            (
                "never connects",
                true,
                r#"quota_limiting_copy_reads_total{resource="logs_mb_ingested",result="failure",error="not_connected"} 1"#,
            ),
            (
                "hangs after it connects",
                false,
                r#"quota_limiting_copy_reads_total{resource="logs_mb_ingested",result="failure",error="timeout"} 1"#,
            ),
        ] {
            let (shared, copy) = stores();
            copy.never_connects.store(never_connects, Ordering::SeqCst);
            let ((limited, elapsed), rendered) = run_paused(async {
                let _held = copy.held_reads.clone().write_owned().await;
                let quota = quota_limiting(&shared, &copy, QuotaCopyReadMode::Live);
                let started = tokio::time::Instant::now();
                let limited = quota
                    .is_team_token_quota_limited(LIMITED_TOKEN, RESOURCE)
                    .await
                    .unwrap();
                (limited, started.elapsed())
            });
            assert_eq!(
                (
                    limited,
                    elapsed < QUOTA_LIMITING_COPY_TIMEOUT * 2,
                    shared.reads.load(Ordering::SeqCst),
                    series(&rendered, "quota_limiting_copy_reads_total"),
                ),
                (false, true, 0, vec![copy_read]),
                "copy {copy_state}, answered after {elapsed:?}"
            );
        }
    }

    #[test]
    fn shadow_answers_from_shared_redis_and_compares_one_copy_read_at_a_time() {
        for (result, copy_limits_other_token, copy_fails) in [
            ("match", false, false),
            ("mismatch", true, false),
            ("error", false, true),
        ] {
            let (shared, copy) = stores();
            if copy_limits_other_token {
                copy.limit(OTHER_TOKEN);
            }
            if copy_fails {
                copy.fail_reads(connection_closed);
            }
            let (answers, rendered) = run_paused(async {
                let held = copy.held_reads.clone().write_owned().await;
                let quota = quota_limiting(&shared, &copy, QuotaCopyReadMode::Shadow);
                let refresh = || quota.loader.mark_for_refresh(&[RESOURCE.to_string()]);
                let (limited, other) = tokio::join!(
                    quota.is_team_token_quota_limited(LIMITED_TOKEN, RESOURCE),
                    quota.is_team_token_quota_limited(OTHER_TOKEN, RESOURCE)
                );
                refresh();
                quota
                    .is_team_token_quota_limited(LIMITED_TOKEN, RESOURCE)
                    .await
                    .unwrap();
                drop(held);
                tokio::time::sleep(Duration::from_secs(1)).await;
                refresh();
                quota
                    .is_team_token_quota_limited(LIMITED_TOKEN, RESOURCE)
                    .await
                    .unwrap();
                tokio::time::sleep(Duration::from_secs(1)).await;
                (limited.unwrap(), other.unwrap())
            });
            let comparisons = format!(
                r#"quota_limiting_shadow_comparisons_total{{resource="logs_mb_ingested",result="{result}"}} 2"#
            );
            assert_eq!(
                (
                    answers,
                    shared.reads.load(Ordering::SeqCst),
                    copy.reads.load(Ordering::SeqCst),
                    series(&rendered, "quota_limiting_shadow_comparisons_total"),
                ),
                ((true, false), 3, 2, vec![comparisons.as_str()]),
                "{result}"
            );
        }
    }

    #[test]
    fn redis_targets_read_like_ioredis() {
        let info = connection_info(&RedisTarget {
            url_or_host: "logs-redis.internal".into(),
            port: Some(6380),
            password: None,
            tls: true,
        })
        .unwrap();
        assert!(
            matches!(info.addr, ConnectionAddr::TcpTls { ref host, port: 6380, .. } if host == "logs-redis.internal")
        );
        let info = connection_info(&RedisTarget {
            url_or_host: "redis://127.0.0.1".into(),
            port: None,
            password: Some("pw".into()),
            tls: false,
        })
        .unwrap();
        assert!(matches!(info.addr, ConnectionAddr::Tcp(_, 6379)));
        assert_eq!(info.redis.password.as_deref(), Some("pw"));
    }
}
