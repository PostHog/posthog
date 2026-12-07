use std::sync::Arc;
use std::time::{Duration, Instant};

use arc_swap::ArcSwapOption;
use async_trait::async_trait;
use metrics::counter;
use tokio::sync::MutexGuard;
use tracing::warn;

use crate::pipeline::{PipelineCommand, PipelineResult};
use crate::{Client, CompressionConfig, CustomRedisError, RedisClient, RedisValueFormat};

const CONNECT_COOLDOWN: Duration = Duration::from_secs(5);
const CONNECT_BUDGET_MARGIN: Duration = Duration::from_millis(500);

/// Connects on the first read, so a cache that is down at startup cannot fail or block the
/// caller. Only `zrangebyscore` reads; `heal` and `reconnect` act only on an open connection, and
/// every other method returns an error.
pub struct LazyQuotaRedisClient {
    url: String,
    response_timeout: Duration,
    connection_timeout: Duration,
    connect_cooldown: Duration,
    client: ArcSwapOption<RedisClient>,
    /// Also serializes connect attempts, so concurrent first reads start one connect.
    cooldown_started_at: tokio::sync::Mutex<Option<Instant>>,
    /// A failed read or a `heal` that finds a heal running returns at once rather than queue on
    /// its connect.
    heal_running: tokio::sync::Mutex<()>,
}

impl LazyQuotaRedisClient {
    /// Do not time out reads before the connect budget ends: a dropped connect sets no cooldown.
    pub fn new(
        url: String,
        response_timeout: Duration,
        connection_timeout: Duration,
    ) -> Result<Self, CustomRedisError> {
        Self::with_cooldown(url, response_timeout, connection_timeout, CONNECT_COOLDOWN)
    }

    fn with_cooldown(
        url: String,
        response_timeout: Duration,
        connection_timeout: Duration,
        connect_cooldown: Duration,
    ) -> Result<Self, CustomRedisError> {
        if response_timeout.is_zero() || connection_timeout.is_zero() {
            return Err(CustomRedisError::InvalidConfiguration(
                "lazy quota client timeouts must be greater than zero".to_string(),
            ));
        }
        redis::Client::open(url.as_str())?;
        Ok(Self {
            url,
            response_timeout,
            connection_timeout,
            connect_cooldown,
            client: ArcSwapOption::empty(),
            cooldown_started_at: tokio::sync::Mutex::new(None),
            heal_running: tokio::sync::Mutex::new(()),
        })
    }

    async fn connected_client(&self) -> Result<Arc<RedisClient>, CustomRedisError> {
        if let Some(client) = self.client.load_full() {
            return Ok(client);
        }
        let mut cooldown_started_at = self.cooldown_started_at.lock().await;
        if let Some(client) = self.client.load_full() {
            return Ok(client);
        }
        if cooldown_started_at.is_some_and(|started| started.elapsed() < self.connect_cooldown) {
            return Err(not_connected());
        }
        let connect = RedisClient::with_config(
            self.url.clone(),
            CompressionConfig::disabled(),
            RedisValueFormat::default(),
            Some(self.response_timeout),
            Some(self.connection_timeout),
        );
        let connect_budget = self.connection_timeout + CONNECT_BUDGET_MARGIN;
        let attempt = tokio::time::timeout(connect_budget, connect)
            .await
            .unwrap_or(Err(CustomRedisError::Timeout));
        match attempt {
            Ok(client) => {
                let client = Arc::new(client);
                self.client.store(Some(client.clone()));
                Ok(client)
            }
            Err(error) => {
                *cooldown_started_at = Some(Instant::now());
                counter!("lazy_quota_redis_connect_failures_total").increment(1);
                warn!(%error, "quota Redis connect attempt failed");
                Err(error)
            }
        }
    }

    fn try_start_heal(&self) -> Option<MutexGuard<'_, ()>> {
        let heal_running = self.heal_running.try_lock().ok()?;
        counter!("lazy_quota_redis_heal_requests_total").increment(1);
        Some(heal_running)
    }
}

/// An IO error, so the quota observation runner counts a read in the cooldown as not connected.
fn not_connected() -> CustomRedisError {
    CustomRedisError::from(redis::RedisError::from((
        redis::ErrorKind::IoError,
        "quota Redis not connected; next connect attempt after the cooldown",
    )))
}

fn unsupported(method: &str) -> CustomRedisError {
    CustomRedisError::InvalidConfiguration(format!(
        "{method} is not supported by the lazy quota client"
    ))
}

#[async_trait]
impl Client for LazyQuotaRedisClient {
    async fn zrangebyscore(
        &self,
        k: String,
        min: String,
        max: String,
    ) -> Result<Vec<String>, CustomRedisError> {
        let client = self.connected_client().await?;
        let result = client.zrangebyscore(k, min, max).await;
        if let Err(error) = &result {
            // A response timeout is not unrecoverable, but a hung connection never answers again.
            if matches!(error, CustomRedisError::Timeout) || error.is_unrecoverable_error() {
                if let Some(_heal_running) = self.try_start_heal() {
                    warn!(%error, "quota Redis read failed; asking the connection to heal");
                    client.heal_connection().await;
                }
            }
        }
        result
    }

    async fn heal(&self) {
        let Some(client) = self.client.load_full() else {
            return;
        };
        if let Some(_heal_running) = self.try_start_heal() {
            client.heal_connection().await;
        }
    }

    async fn reconnect(&self) -> bool {
        match self.client.load_full() {
            Some(client) => client.reconnect().await,
            None => false,
        }
    }

    async fn zrangebyscore_limit(
        &self,
        _k: String,
        _min: String,
        _max: String,
        _o: isize,
        _c: isize,
    ) -> Result<Vec<String>, CustomRedisError> {
        Err(unsupported("zrangebyscore_limit"))
    }
    async fn zrangebyscore_withscores_limit(
        &self,
        _k: String,
        _min: String,
        _max: String,
        _o: isize,
        _c: isize,
    ) -> Result<Vec<(String, f64)>, CustomRedisError> {
        Err(unsupported("zrangebyscore_withscores_limit"))
    }
    async fn zadd(&self, _k: String, _m: String, _s: i64) -> Result<(), CustomRedisError> {
        Err(unsupported("zadd"))
    }
    async fn zadd_nx(&self, _k: String, _m: String, _s: i64) -> Result<(), CustomRedisError> {
        Err(unsupported("zadd_nx"))
    }
    async fn zrem(&self, _k: String, _m: String) -> Result<(), CustomRedisError> {
        Err(unsupported("zrem"))
    }
    async fn hincrby(&self, _k: String, _v: String, _c: i64) -> Result<(), CustomRedisError> {
        Err(unsupported("hincrby"))
    }
    async fn get(&self, _k: String) -> Result<String, CustomRedisError> {
        Err(unsupported("get"))
    }
    async fn get_with_format(
        &self,
        _k: String,
        _f: RedisValueFormat,
    ) -> Result<String, CustomRedisError> {
        Err(unsupported("get_with_format"))
    }
    async fn get_raw_bytes(&self, _k: String) -> Result<Vec<u8>, CustomRedisError> {
        Err(unsupported("get_raw_bytes"))
    }
    async fn set_bytes(
        &self,
        _k: String,
        _v: Vec<u8>,
        _t: Option<u64>,
    ) -> Result<(), CustomRedisError> {
        Err(unsupported("set_bytes"))
    }
    async fn set(&self, _k: String, _v: String) -> Result<(), CustomRedisError> {
        Err(unsupported("set"))
    }
    async fn set_with_format(
        &self,
        _k: String,
        _v: String,
        _f: RedisValueFormat,
    ) -> Result<(), CustomRedisError> {
        Err(unsupported("set_with_format"))
    }
    async fn setex(&self, _k: String, _v: String, _s: u64) -> Result<(), CustomRedisError> {
        Err(unsupported("setex"))
    }
    async fn setex_with_format(
        &self,
        _k: String,
        _v: String,
        _s: u64,
        _f: RedisValueFormat,
    ) -> Result<(), CustomRedisError> {
        Err(unsupported("setex_with_format"))
    }
    async fn set_nx_ex(&self, _k: String, _v: String, _s: u64) -> Result<bool, CustomRedisError> {
        Err(unsupported("set_nx_ex"))
    }
    async fn set_nx_ex_with_format(
        &self,
        _k: String,
        _v: String,
        _s: u64,
        _f: RedisValueFormat,
    ) -> Result<bool, CustomRedisError> {
        Err(unsupported("set_nx_ex_with_format"))
    }
    async fn batch_incr_by_expire_nx(
        &self,
        _i: Vec<(String, i64)>,
        _t: usize,
    ) -> Result<(), CustomRedisError> {
        Err(unsupported("batch_incr_by_expire_nx"))
    }
    async fn batch_incr_by_expire(
        &self,
        _i: Vec<(String, i64)>,
        _t: usize,
    ) -> Result<(), CustomRedisError> {
        Err(unsupported("batch_incr_by_expire"))
    }
    async fn batch_incr_by_expire_at(
        &self,
        _i: Vec<(String, i64, i64)>,
    ) -> Result<(), CustomRedisError> {
        Err(unsupported("batch_incr_by_expire_at"))
    }
    async fn del(&self, _k: String) -> Result<(), CustomRedisError> {
        Err(unsupported("del"))
    }
    async fn hget(&self, _k: String, _f: String) -> Result<String, CustomRedisError> {
        Err(unsupported("hget"))
    }
    async fn scard(&self, _k: String) -> Result<u64, CustomRedisError> {
        Err(unsupported("scard"))
    }
    async fn mget(&self, _k: Vec<String>) -> Result<Vec<Option<Vec<u8>>>, CustomRedisError> {
        Err(unsupported("mget"))
    }
    async fn get_multiple(
        &self,
        _k: Vec<String>,
    ) -> Result<Vec<Option<Vec<u8>>>, CustomRedisError> {
        Err(unsupported("get_multiple"))
    }
    async fn scard_multiple(&self, _k: Vec<String>) -> Result<Vec<u64>, CustomRedisError> {
        Err(unsupported("scard_multiple"))
    }
    async fn batch_sadd_expire(
        &self,
        _i: Vec<(String, String)>,
        _t: usize,
    ) -> Result<(), CustomRedisError> {
        Err(unsupported("batch_sadd_expire"))
    }
    async fn batch_set_nx_ex(
        &self,
        _i: Vec<(String, String, usize)>,
    ) -> Result<Vec<bool>, CustomRedisError> {
        Err(unsupported("batch_set_nx_ex"))
    }
    async fn batch_del(&self, _k: Vec<String>) -> Result<(), CustomRedisError> {
        Err(unsupported("batch_del"))
    }
    async fn execute_pipeline(
        &self,
        _c: Vec<PipelineCommand>,
    ) -> Result<Vec<Result<PipelineResult, CustomRedisError>>, CustomRedisError> {
        Err(unsupported("execute_pipeline"))
    }
}

#[cfg(test)]
mod tests {
    use std::fmt::Debug;
    use std::sync::Mutex;

    use metrics_util::debugging::{DebugValue, DebuggingRecorder, Snapshotter};
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
    use tokio::net::tcp::OwnedReadHalf;
    use tokio::net::{TcpListener, TcpStream};
    use tokio::sync::watch;
    use tokio::task::JoinSet;

    use super::*;

    const RESPONSE_TIMEOUT: Duration = Duration::from_millis(500);
    const CONNECTION_TIMEOUT: Duration = Duration::from_secs(1);
    const TEST_COOLDOWN: Duration = Duration::from_millis(500);
    const HANG_GUARD: Duration = Duration::from_secs(10);
    const KEY: &str = "@posthog/quota-limits/events";
    const MEMBER: &str = "phc_live";

    #[derive(Clone, Copy, Debug)]
    enum Fault {
        Fail,
        Hang,
        Close,
    }

    /// Fault, and the index of the first connection it spares.
    type FaultPlan = Arc<Mutex<(Option<Fault>, usize)>>;

    /// A Redis node that answers the connection setup and `ZRANGEBYSCORE`.
    struct FakeNode {
        port: u16,
        connections: watch::Receiver<usize>,
        fault: FaultPlan,
    }

    impl FakeNode {
        async fn start() -> Self {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let port = listener.local_addr().unwrap().port();
            let (accept_count, connections) = watch::channel(0);
            let fault: FaultPlan = Arc::new(Mutex::new((None, 0)));
            let accept_fault = fault.clone();
            tokio::spawn(async move {
                while let Ok((socket, _)) = listener.accept().await {
                    let index = *accept_count.borrow();
                    accept_count.send_replace(index + 1);
                    tokio::spawn(serve(socket, index, accept_fault.clone()));
                }
            });
            Self {
                port,
                connections,
                fault,
            }
        }

        fn url(&self) -> String {
            format!("redis://127.0.0.1:{}", self.port)
        }

        fn fault_every_connection(&self, fault: Option<Fault>) {
            *self.fault.lock().unwrap() = (fault, usize::MAX);
        }

        fn fault_open_connections(&self, fault: Fault) {
            *self.fault.lock().unwrap() = (Some(fault), self.connections());
        }

        fn connections(&self) -> usize {
            *self.connections.borrow()
        }

        async fn wait_for_connections(&self, count: usize) {
            let mut connections = self.connections.clone();
            tokio::time::timeout(HANG_GUARD, connections.wait_for(|opened| *opened >= count))
                .await
                .expect("the node must accept the connection")
                .unwrap();
        }
    }

    async fn serve(socket: TcpStream, index: usize, plan: FaultPlan) {
        let (read, mut write) = socket.into_split();
        let mut read = BufReader::new(read);
        while let Some(command) = read_command_name(&mut read).await {
            let (fault, first_spared) = *plan.lock().unwrap();
            let reply = match fault.filter(|_| index < first_spared) {
                Some(Fault::Hang) => continue,
                Some(Fault::Close) => return,
                Some(Fault::Fail) => "-ERR fake failure\r\n".to_string(),
                None if command.eq_ignore_ascii_case("ZRANGEBYSCORE") => {
                    format!("*1\r\n${}\r\n{MEMBER}\r\n", MEMBER.len())
                }
                None => "+OK\r\n".to_string(),
            };
            if write.write_all(reply.as_bytes()).await.is_err() {
                return;
            }
        }
    }

    /// Reads each argument as one line, so no argument may hold CRLF.
    async fn read_command_name(read: &mut BufReader<OwnedReadHalf>) -> Option<String> {
        let mut line = String::new();
        read.read_line(&mut line)
            .await
            .ok()
            .filter(|read| *read > 0)?;
        let count: usize = line.trim_end().strip_prefix('*')?.parse().ok()?;
        let mut name = String::new();
        for index in 0..count * 2 {
            line.clear();
            read.read_line(&mut line).await.ok()?;
            if index == 1 {
                name = line.trim_end().to_string();
            }
        }
        Some(name)
    }

    fn client_for(node: &FakeNode) -> LazyQuotaRedisClient {
        LazyQuotaRedisClient::with_cooldown(
            node.url(),
            RESPONSE_TIMEOUT,
            CONNECTION_TIMEOUT,
            TEST_COOLDOWN,
        )
        .unwrap()
    }

    async fn read(client: &LazyQuotaRedisClient) -> Result<Vec<String>, CustomRedisError> {
        tokio::time::timeout(
            HANG_GUARD,
            client.zrangebyscore(KEY.to_string(), "0".to_string(), "+inf".to_string()),
        )
        .await
        .expect("a read must end within its timeouts")
    }

    fn counted(snapshotter: &Snapshotter, name: &str) -> u64 {
        snapshotter
            .snapshot()
            .into_vec()
            .into_iter()
            .find_map(|(key, _, _, value)| match value {
                DebugValue::Counter(count) if key.key().name() == name => Some(count),
                _ => None,
            })
            .unwrap_or(0)
    }

    fn assert_unsupported<T: Debug>(result: Result<T, CustomRedisError>, method: &str) {
        match result {
            Err(CustomRedisError::InvalidConfiguration(message)) => assert_eq!(
                message,
                format!("{method} is not supported by the lazy quota client")
            ),
            other => panic!("{method} returned {other:?}"),
        }
    }

    #[tokio::test]
    async fn unsupported_methods_fail_without_io() {
        let node = FakeNode::start().await;
        let client =
            LazyQuotaRedisClient::new(node.url(), RESPONSE_TIMEOUT, CONNECTION_TIMEOUT).unwrap();
        let key = || KEY.to_string();
        let format = RedisValueFormat::Utf8;

        assert_unsupported(
            client.zrangebyscore_limit(key(), key(), key(), 0, 1).await,
            "zrangebyscore_limit",
        );
        assert_unsupported(
            client
                .zrangebyscore_withscores_limit(key(), key(), key(), 0, 1)
                .await,
            "zrangebyscore_withscores_limit",
        );
        assert_unsupported(client.zadd(key(), key(), 1).await, "zadd");
        assert_unsupported(client.zadd_nx(key(), key(), 1).await, "zadd_nx");
        assert_unsupported(client.zrem(key(), key()).await, "zrem");
        assert_unsupported(client.hincrby(key(), key(), 1).await, "hincrby");
        assert_unsupported(client.get(key()).await, "get");
        assert_unsupported(
            client.get_with_format(key(), format).await,
            "get_with_format",
        );
        assert_unsupported(client.get_raw_bytes(key()).await, "get_raw_bytes");
        assert_unsupported(client.set_bytes(key(), vec![], None).await, "set_bytes");
        assert_unsupported(client.set(key(), key()).await, "set");
        assert_unsupported(
            client.set_with_format(key(), key(), format).await,
            "set_with_format",
        );
        assert_unsupported(client.setex(key(), key(), 1).await, "setex");
        assert_unsupported(
            client.setex_with_format(key(), key(), 1, format).await,
            "setex_with_format",
        );
        assert_unsupported(client.set_nx_ex(key(), key(), 1).await, "set_nx_ex");
        assert_unsupported(
            client.set_nx_ex_with_format(key(), key(), 1, format).await,
            "set_nx_ex_with_format",
        );
        assert_unsupported(
            client.batch_incr_by_expire_nx(vec![(key(), 1)], 1).await,
            "batch_incr_by_expire_nx",
        );
        assert_unsupported(
            client.batch_incr_by_expire(vec![(key(), 1)], 1).await,
            "batch_incr_by_expire",
        );
        assert_unsupported(
            client.batch_incr_by_expire_at(vec![(key(), 1, 1)]).await,
            "batch_incr_by_expire_at",
        );
        assert_unsupported(client.del(key()).await, "del");
        assert_unsupported(client.hget(key(), key()).await, "hget");
        assert_unsupported(client.scard(key()).await, "scard");
        assert_unsupported(client.mget(vec![key()]).await, "mget");
        assert_unsupported(client.get_multiple(vec![key()]).await, "get_multiple");
        assert_unsupported(client.scard_multiple(vec![key()]).await, "scard_multiple");
        assert_unsupported(
            client.batch_sadd_expire(vec![(key(), key())], 1).await,
            "batch_sadd_expire",
        );
        assert_unsupported(
            client.batch_set_nx_ex(vec![(key(), key(), 1)]).await,
            "batch_set_nx_ex",
        );
        assert_unsupported(client.batch_del(vec![key()]).await, "batch_del");
        assert_unsupported(client.execute_pipeline(vec![]).await, "execute_pipeline");

        assert_eq!(node.connections(), 0);
    }

    #[test]
    fn construction_does_no_io_and_fails_only_for_a_bad_url_or_a_zero_timeout() {
        let unroutable = "redis://192.0.2.1:6379".to_string();
        assert!(LazyQuotaRedisClient::new(
            unroutable.clone(),
            RESPONSE_TIMEOUT,
            CONNECTION_TIMEOUT
        )
        .is_ok());

        for (response_timeout, connection_timeout) in [
            (Duration::ZERO, CONNECTION_TIMEOUT),
            (RESPONSE_TIMEOUT, Duration::ZERO),
        ] {
            let error =
                LazyQuotaRedisClient::new(unroutable.clone(), response_timeout, connection_timeout)
                    .err()
                    .expect("a zero timeout must fail");
            assert!(
                matches!(error, CustomRedisError::InvalidConfiguration(_)),
                "{error:?}"
            );
        }

        let bad_url = "redis://:hunter2@127.0.0.1:no-port".to_string();
        let error = LazyQuotaRedisClient::new(bad_url, RESPONSE_TIMEOUT, CONNECTION_TIMEOUT)
            .err()
            .expect("a URL that does not parse must fail");
        assert!(!error.to_string().contains("hunter2"), "{error}");
    }

    #[tokio::test]
    async fn a_node_that_does_not_answer_at_startup_is_retried_after_the_cooldown() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _metrics = metrics::set_default_local_recorder(&recorder);
        let node = FakeNode::start().await;
        node.fault_every_connection(Some(Fault::Hang));
        let client = client_for(&node);

        let first = read(&client).await;
        assert!(matches!(first, Err(CustomRedisError::Timeout)), "{first:?}");
        assert_eq!(node.connections(), 1);

        assert!(read(&client).await.is_err());
        assert_eq!(
            node.connections(),
            1,
            "a read in the cooldown must not connect"
        );

        node.fault_every_connection(None);
        tokio::time::sleep(TEST_COOLDOWN).await;
        let (first, second) = tokio::join!(read(&client), read(&client));
        assert_eq!(first.unwrap(), vec![MEMBER.to_string()]);
        assert_eq!(second.unwrap(), vec![MEMBER.to_string()]);
        assert_eq!(
            node.connections(),
            2,
            "concurrent reads must share one connect"
        );
        assert_eq!(
            counted(&snapshotter, "lazy_quota_redis_connect_failures_total"),
            1,
            "only the attempt that failed counts"
        );
    }

    #[tokio::test]
    async fn a_failed_read_rebuilds_the_connection_only_when_it_is_broken() {
        for (fault, rebuilds) in [
            (Fault::Hang, true),
            (Fault::Close, true),
            (Fault::Fail, false),
        ] {
            let node = FakeNode::start().await;
            let client = client_for(&node);
            assert_eq!(read(&client).await.unwrap(), vec![MEMBER.to_string()]);

            node.fault_open_connections(fault);
            let error = read(&client).await.unwrap_err();
            let is_original_error = match fault {
                Fault::Hang => matches!(error, CustomRedisError::Timeout),
                Fault::Close => error.is_unrecoverable_error(),
                Fault::Fail => matches!(&error, CustomRedisError::Redis(reply)
                    if reply.kind() == redis::ErrorKind::ResponseError),
            };
            assert!(is_original_error, "{fault:?}: {error:?}");
            assert_eq!(node.connections(), 1 + usize::from(rebuilds), "{fault:?}");
            if rebuilds {
                let healed = read(&client).await;
                assert_eq!(healed.unwrap(), vec![MEMBER.to_string()], "{fault:?}");
            }
        }
    }

    #[tokio::test]
    async fn failed_reads_return_at_once_while_another_read_heals() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _metrics = metrics::set_default_local_recorder(&recorder);
        let node = FakeNode::start().await;
        let heal_outlasts_test = HANG_GUARD * 6;
        let client = Arc::new(
            LazyQuotaRedisClient::with_cooldown(
                node.url(),
                RESPONSE_TIMEOUT,
                heal_outlasts_test,
                TEST_COOLDOWN,
            )
            .unwrap(),
        );
        assert_eq!(read(&client).await.unwrap(), vec![MEMBER.to_string()]);

        node.fault_every_connection(Some(Fault::Hang));
        let mut reads = JoinSet::new();
        for _ in 0..3 {
            let client = client.clone();
            reads.spawn(async move {
                client
                    .zrangebyscore(KEY.to_string(), "0".to_string(), "+inf".to_string())
                    .await
            });
        }
        for _ in 0..2 {
            let result = tokio::time::timeout(HANG_GUARD, reads.join_next())
                .await
                .expect("a failed read must not wait for another read's heal")
                .unwrap()
                .unwrap();
            assert!(
                matches!(result, Err(CustomRedisError::Timeout)),
                "{result:?}"
            );
        }
        node.wait_for_connections(2).await;

        assert!(
            reads.try_join_next().is_none(),
            "one read must still be healing"
        );
        assert_eq!(node.connections(), 2, "only one read may rebuild");
        assert_eq!(
            counted(&snapshotter, "lazy_quota_redis_heal_requests_total"),
            1
        );

        tokio::time::timeout(HANG_GUARD, client.heal())
            .await
            .expect("heal must not wait for a running heal");
        assert_eq!(node.connections(), 2);
        assert_eq!(
            counted(&snapshotter, "lazy_quota_redis_heal_requests_total"),
            1
        );
    }

    #[tokio::test]
    async fn heal_and_reconnect_replace_an_open_connection_and_never_open_the_first() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _metrics = metrics::set_default_local_recorder(&recorder);
        let node = FakeNode::start().await;
        let client = client_for(&node);

        client.heal().await;
        assert!(!client.reconnect().await);
        assert_eq!(node.connections(), 0);
        assert_eq!(
            counted(&snapshotter, "lazy_quota_redis_heal_requests_total"),
            0
        );

        assert_eq!(read(&client).await.unwrap(), vec![MEMBER.to_string()]);
        node.fault_open_connections(Fault::Close);
        client.heal().await;
        assert_eq!(
            read(&client)
                .await
                .expect("heal must replace the connection"),
            vec![MEMBER.to_string()]
        );
        assert_eq!(
            counted(&snapshotter, "lazy_quota_redis_heal_requests_total"),
            1
        );

        node.fault_open_connections(Fault::Close);
        assert!(client.reconnect().await);
        assert_eq!(
            read(&client)
                .await
                .expect("reconnect must replace the connection"),
            vec![MEMBER.to_string()]
        );
        assert_eq!(node.connections(), 3);
    }
}
