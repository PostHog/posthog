use std::net::TcpListener;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use logs_ingestion::rate_limiter::{
    token_bucket_v2, RedisTokenBucket, ScriptCall, TokenBucketRedis,
};
use logs_ingestion::service::redis_deps::ReconnectingRedis;

fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn start_redis(port: u16) -> Option<Child> {
    let child = Command::new("redis-server")
        .args([
            "--port",
            &port.to_string(),
            "--save",
            "",
            "--appendonly",
            "no",
        ])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    for _ in 0..100 {
        if std::net::TcpStream::connect(("127.0.0.1", port)).is_ok() {
            return Some(child);
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    None
}

#[tokio::test]
async fn a_redis_restart_does_not_fail_the_next_rate_limit_call() {
    let port = free_port();
    let Some(mut server) = start_redis(port) else {
        eprintln!("redis-server not available, skipping");
        return;
    };
    let url = format!("redis://127.0.0.1:{port}");
    let redis = ReconnectingRedis::new(
        redis::IntoConnectionInfo::into_connection_info(url.as_str()).unwrap(),
    )
    .unwrap();
    let bucket = RedisTokenBucket::new(redis);
    let calls = [ScriptCall {
        key: "@test/reconnect".into(),
        args: ["10", "1", "100", "1000", "60"].map(String::from).to_vec(),
    }];
    bucket
        .eval_pipeline(token_bucket_v2(), &calls)
        .await
        .unwrap();

    server.kill().unwrap();
    server.wait().unwrap();
    let mut server = start_redis(port).expect("restart redis");

    // The restart flushed the script, so this pipeline gets NOSCRIPT and the next one loads it again.
    let first = bucket.eval_pipeline(token_bucket_v2(), &calls).await;
    let second = bucket.eval_pipeline(token_bucket_v2(), &calls).await;
    server.kill().unwrap();
    server.wait().unwrap();
    first.expect("first call after restart");
    let replies = second.expect("second call after restart");
    assert!(replies[0].is_ok(), "{replies:?}");
}
