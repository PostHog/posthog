//! The router in front of a real pyarrow Flight server. Needs a Python with
//! pyarrow: `PYARROW_PYTHON=/path/to/python cargo test -p
//! connector-gateway-router --test pyarrow -- --ignored`.

mod support;

use std::process::Stdio;
use std::time::Duration;

use connector_gateway_router::proto::Action;
use support::Harness;
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::{Child, Command};
use tonic::{Code, Request};

struct PyarrowWorker {
    // Killed on drop.
    _child: Child,
    url: String,
}

impl PyarrowWorker {
    async fn start() -> Self {
        let port = {
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            listener.local_addr().unwrap().port()
        };
        let python = std::env::var("PYARROW_PYTHON").unwrap_or_else(|_| "python3".to_string());
        let script = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/pyarrow_worker.py");
        let mut child = Command::new(python)
            .arg("-I")
            .arg(script)
            .arg(port.to_string())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .expect("failed to start the pyarrow worker");
        let mut lines = BufReader::new(child.stdout.take().unwrap()).lines();
        let ready = tokio::time::timeout(Duration::from_secs(30), lines.next_line())
            .await
            .expect("the pyarrow worker did not start")
            .unwrap();
        assert_eq!(ready.as_deref(), Some("READY"));
        Self {
            _child: child,
            url: format!("http://127.0.0.1:{port}"),
        }
    }
}

/// A call of the default contract action whose body tells the pyarrow worker
/// what to do (`test_behavior`), because the router refuses action types
/// that the contract does not list.
fn action(router: &Harness, kind: &str) -> Request<Action> {
    let body = format!(
        r#"{{"contract_version":{},"action":"{}","test_behavior":"{kind}"}}"#,
        connector_gateway_router::contract::CONTRACT_VERSION,
        support::DEFAULT_ACTION
    );
    router.action(body.into_bytes())
}

#[tokio::test]
#[ignore = "needs a Python with pyarrow, see the module docs"]
async fn test_router_in_front_of_pyarrow() {
    let worker = PyarrowWorker::start().await;
    let router = Harness::start(&[]).await;
    router.set_member_urls(&[&worker.url]);

    let mut request = action(&router, "echo");
    request.set_timeout(Duration::from_secs(5));
    request
        .metadata_mut()
        .insert("cookie", "sessionid=abc".parse().unwrap());
    let bodies = router.call(request).await.unwrap();
    let headers: serde_json::Value = serde_json::from_str(&bodies[0]).unwrap();
    let header = |key: &str| {
        headers
            .get(key)
            .and_then(|v| v[0].as_str())
            .map(str::to_string)
    };
    assert_eq!(
        header("authorization").as_deref(),
        Some("Bearer service-token")
    );
    assert_eq!(header("x-request-id").as_deref(), Some("req-123"));
    assert_eq!(header("cookie"), None);
    let deadline_ms: u64 = header("x-connector-deadline-ms").unwrap().parse().unwrap();
    assert!(deadline_ms > 0 && deadline_ms <= 5000, "got {deadline_ms}");

    // (worker action, code the caller sees, x-connector-attempt)
    let cases = [
        ("refuse:busy", Code::ResourceExhausted, Some("bounced")),
        ("refuse:draining", Code::Unavailable, Some("bounced")),
        (
            "raise:FlightUnavailableError",
            Code::Unavailable,
            Some("possibly_applied"),
        ),
        ("raise:FlightServerError", Code::Unknown, None),
        (
            "raise:FlightUnauthenticatedError",
            Code::Unauthenticated,
            None,
        ),
        ("raise:ArrowInvalid", Code::InvalidArgument, None),
    ];
    for (exception, code, attempt) in cases {
        let status = router.call(action(&router, exception)).await.unwrap_err();
        assert_eq!(status.code(), code, "{exception}: {status:?}");
        let seen = status
            .metadata()
            .get("x-connector-attempt")
            .map(|v| v.to_str().unwrap().to_string());
        assert_eq!(seen.as_deref(), attempt, "{exception}");
    }

    let mut request = action(&router, "slow");
    request.set_timeout(Duration::from_millis(300));
    let status = router.call(request).await.unwrap_err();
    assert_eq!(status.code(), Code::DeadlineExceeded);
}
