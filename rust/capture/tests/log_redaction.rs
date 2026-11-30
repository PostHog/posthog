#[path = "common/integration_utils.rs"]
mod integration_utils;

use std::io;
use std::sync::{Arc, Mutex};

use axum::body::Body;
use axum::http::Request;
use capture::config::CaptureMode;
use capture::v1::analytics::constants::CAPTURE_V1_PATH;
use capture::v1::constants::{
    POSTHOG_ATTEMPT, POSTHOG_REQUEST_ID, POSTHOG_REQUEST_TIMESTAMP, POSTHOG_SDK_INFO,
};
use integration_utils::build_router_for_mode;
use rstest::rstest;
use tower::ServiceExt;
use tracing_subscriber::fmt::format::FmtSpan;
use tracing_subscriber::fmt::MakeWriter;

const PERSONAL_API_KEY: &str = "phx_testonlynotarealpersonalkey0001";
const LEGACY_PERSONAL_API_KEY: &str = "testonly-not-a-real-legacy-personal-key-001";
const COOKIE_VALUE: &str = "testonlynotarealsessioncookie0001";

#[derive(Clone, Default)]
struct LogBuffer(Arc<Mutex<Vec<u8>>>);

impl LogBuffer {
    fn contents(&self) -> String {
        String::from_utf8(self.0.lock().unwrap().clone()).unwrap()
    }
}

impl io::Write for LogBuffer {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl<'a> MakeWriter<'a> for LogBuffer {
    type Writer = LogBuffer;

    fn make_writer(&'a self) -> Self::Writer {
        self.clone()
    }
}

fn v1_request(authorization: &str) -> axum::http::request::Builder {
    Request::post(CAPTURE_V1_PATH)
        .header("Authorization", authorization)
        .header("Content-Type", "application/json")
        .header("X-Forwarded-For", "127.0.0.1")
        .header(POSTHOG_SDK_INFO, "posthog-rs/1.0.0")
        .header(POSTHOG_ATTEMPT, "1")
        .header(POSTHOG_REQUEST_TIMESTAMP, "2025-07-01T11:00:00Z")
}

fn with_credentials(request: axum::http::request::Builder) -> axum::http::request::Builder {
    request
        .header("Authorization", format!("Bearer {PERSONAL_API_KEY}"))
        .header("Cookie", format!("session={COOKIE_VALUE}"))
        .header("X-Forwarded-For", "127.0.0.1")
        .header("Content-Type", "application/json")
}

fn v0_event_request(token: &str) -> Request<Body> {
    let body = format!(r#"{{"token":"{token}","event":"e","distinct_id":"d","properties":{{}}}}"#);
    with_credentials(Request::post("/i/v0/e"))
        .body(Body::from(body))
        .unwrap()
}

fn otel_request() -> Request<Body> {
    with_credentials(Request::post("/i/v0/ai/otel"))
        .body(Body::from("{}"))
        .unwrap()
}

fn v1_with_all_headers(authorization: &str) -> Request<Body> {
    v1_request(authorization)
        .header(POSTHOG_REQUEST_ID, "0195ea43-5a3c-7c3a-8f2e-1b2c3d4e5f60")
        .body(Body::from("{}"))
        .unwrap()
}

fn v1_legacy_key_with_missing_header() -> Request<Body> {
    v1_request(&format!("Bearer {LEGACY_PERSONAL_API_KEY}"))
        .body(Body::from("{}"))
        .unwrap()
}

#[rstest]
#[case::v0_event(CaptureMode::Events, v0_event_request("phc_log_redaction_token"))]
#[case::v0_legacy_key(CaptureMode::Events, v0_event_request(LEGACY_PERSONAL_API_KEY))]
#[case::otel(CaptureMode::Ai, otel_request())]
#[case::v1_personal_api_key(
    CaptureMode::Events,
    v1_with_all_headers(&format!("Bearer {PERSONAL_API_KEY}"))
)]
#[case::v1_repeated_scheme(
    CaptureMode::Events,
    v1_with_all_headers(&format!("Bearer Bearer {PERSONAL_API_KEY}"))
)]
#[case::v1_no_scheme(CaptureMode::Events, v1_with_all_headers(PERSONAL_API_KEY))]
#[case::v1_legacy_key(
    CaptureMode::Events,
    v1_with_all_headers(&format!("Bearer {LEGACY_PERSONAL_API_KEY}"))
)]
#[case::v1_missing_header(CaptureMode::Events, v1_legacy_key_with_missing_header())]
#[case::v1_key_after_project_token(
    CaptureMode::Events,
    v1_with_all_headers(&format!("Bearer phc_t {PERSONAL_API_KEY}"))
)]
#[case::v1_legacy_key_after_project_token(
    CaptureMode::Events,
    v1_with_all_headers(&format!("Bearer phc_t {LEGACY_PERSONAL_API_KEY}"))
)]
#[tokio::test]
async fn request_credentials_stay_out_of_logs(
    #[case] mode: CaptureMode,
    #[case] request: Request<Body>,
) {
    // FmtSpan::NEW so that a span field shows up even when no event fires inside the span.
    let logs = LogBuffer::default();
    let subscriber = tracing_subscriber::fmt()
        .json()
        .flatten_event(true)
        .with_current_span(true)
        .with_span_list(true)
        .with_span_events(FmtSpan::NEW)
        .with_max_level(tracing::Level::TRACE)
        .with_writer(logs.clone())
        .finish();
    let _guard = tracing::subscriber::set_default(subscriber);

    build_router_for_mode(mode).oneshot(request).await.unwrap();

    let output = logs.contents();
    assert!(!output.is_empty(), "the request logged nothing");
    for secret in [PERSONAL_API_KEY, LEGACY_PERSONAL_API_KEY, COOKIE_VALUE] {
        assert!(
            !output.contains(secret),
            "{secret} appears in the logs:\n{output}"
        );
    }
}
