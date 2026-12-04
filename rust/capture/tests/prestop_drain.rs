use std::net::SocketAddr;
use std::path::Path;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use rstest::rstest;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};

#[path = "common/utils.rs"]
mod test_utils;
use test_utils::{setup_tracing, DEFAULT_CONFIG};

use capture::config::Config;
use capture::server::serve;
use capture::setup;
use lifecycle::PrestopAction;

async fn start_server(prestop_drain_secs: u64, prestop_path: &Path) -> SocketAddr {
    let mut config = DEFAULT_CONFIG.clone();
    config.noop_sink = true;
    config.prestop_drain_secs = prestop_drain_secs;

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();

    let mut manager = lifecycle::Manager::builder("capture-test")
        .with_trap_signals(false)
        .with_prestop_action(setup::prestop_action(&config))
        .with_prestop_path(prestop_path)
        .build();
    let handles = setup::register_components(&mut manager, &config);
    let monitor = manager.monitor_background();
    let components = setup::build_components(config, std::env::vars().collect(), handles).await;
    tokio::spawn(async move {
        serve(listener, components).await;
        drop(monitor);
    });
    addr
}

// Reads the body too, so the next request on the connection starts on a clean boundary.
async fn get_on(conn: &mut BufReader<TcpStream>, path: &str) -> Result<(u16, Vec<String>)> {
    conn.get_mut()
        .write_all(format!("GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n").as_bytes())
        .await?;
    let mut head = Vec::new();
    loop {
        let mut line = String::new();
        if conn.read_line(&mut line).await? == 0 {
            bail!("connection closed before the response head ended");
        }
        let line = line.trim_end().to_ascii_lowercase();
        if line.is_empty() {
            break;
        }
        head.push(line);
    }
    let status = head
        .first()
        .and_then(|line| line.split_whitespace().nth(1))
        .context("response has no status line")?
        .parse()?;
    let content_length = head
        .iter()
        .find_map(|line| line.strip_prefix("content-length:"))
        .map_or(Ok(0), |len| len.trim().parse())?;
    conn.read_exact(&mut vec![0; content_length]).await?;
    Ok((status, head))
}

async fn connect(addr: SocketAddr) -> Result<BufReader<TcpStream>> {
    Ok(BufReader::new(TcpStream::connect(addr).await?))
}

async fn get_on_new_connection(addr: SocketAddr, path: &str) -> Result<(u16, Vec<String>)> {
    get_on(&mut connect(addr).await?, path).await
}

async fn wait_until_live(addr: SocketAddr) -> Result<()> {
    tokio::time::timeout(Duration::from_secs(10), async {
        loop {
            if let Ok((200, _)) = get_on_new_connection(addr, "/_liveness").await {
                return;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .context("server did not start")
}

fn asks_to_close(head: &[String]) -> bool {
    head.iter().any(|line| line == "connection: close")
}

#[rstest]
#[case::off(0, PrestopAction::Shutdown)]
#[case::on(20, PrestopAction::Drain { max: Duration::from_secs(20) })]
fn prestop_drain_secs_selects_the_prestop_action(
    #[case] prestop_drain_secs: u64,
    #[case] expected: PrestopAction,
) {
    let config = Config {
        prestop_drain_secs,
        ..DEFAULT_CONFIG.clone()
    };
    assert_eq!(setup::prestop_action(&config), expected);
}

#[tokio::test]
async fn drain_serves_and_closes_keep_alive_connections() -> Result<()> {
    setup_tracing();
    let prestop_dir = tempfile::tempdir()?;
    let prestop_path = prestop_dir.path().join("shutdown");
    let addr = start_server(300, &prestop_path).await;
    wait_until_live(addr).await?;

    let mut status_conn = connect(addr).await?;
    let mut fallback_conn = connect(addr).await?;
    for _ in 0..2 {
        let (status, head) = get_on(&mut status_conn, "/_liveness").await?;
        assert_eq!(status, 200);
        assert!(
            !asks_to_close(&head),
            "a serving pod must keep the connection open, got {head:?}"
        );
        let (status, head) = get_on(&mut fallback_conn, "/no-such-route").await?;
        assert_eq!(status, 404);
        assert!(
            !asks_to_close(&head),
            "a serving pod must keep the connection open, got {head:?}"
        );
    }

    std::fs::write(&prestop_path, "")?;
    tokio::time::timeout(Duration::from_secs(5), async {
        while get_on_new_connection(addr, "/_readiness").await?.0 != 503 {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        anyhow::Ok(())
    })
    .await
    .context("readiness did not fail after the pre-stop file appeared")??;

    let (status, head) = get_on_new_connection(addr, "/_liveness").await?;
    assert_eq!(
        status, 200,
        "a draining pod must still accept new connections"
    );
    assert!(
        asks_to_close(&head),
        "a draining pod must close new connections, got {head:?}"
    );

    for (mut conn, path, expected_status) in [
        (status_conn, "/_liveness", 200),
        (fallback_conn, "/no-such-route", 404),
    ] {
        let (status, head) = get_on(&mut conn, path).await?;
        assert_eq!(
            status, expected_status,
            "{path} must still answer while draining"
        );
        assert!(
            asks_to_close(&head),
            "{path} must ask the client to close, got {head:?}"
        );
        let read = tokio::time::timeout(Duration::from_secs(5), conn.read(&mut [0; 1]))
            .await
            .with_context(|| format!("{path}: the server kept the connection open"))??;
        assert_eq!(
            read, 0,
            "{path}: the server must close the connection after the response"
        );
    }
    Ok(())
}

#[tokio::test]
async fn prestop_file_shuts_down_when_drain_is_off() -> Result<()> {
    setup_tracing();
    let prestop_dir = tempfile::tempdir()?;
    let prestop_path = prestop_dir.path().join("shutdown");
    let addr = start_server(0, &prestop_path).await;
    wait_until_live(addr).await?;

    std::fs::write(&prestop_path, "")?;
    tokio::time::timeout(Duration::from_secs(10), async {
        while TcpStream::connect(addr).await.is_ok() {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .context("capture still accepted connections after the pre-stop file appeared")?;
    Ok(())
}
