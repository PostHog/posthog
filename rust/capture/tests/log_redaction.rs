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
const PROJECT_TOKEN: &str = "phc_TestOnlyProjectToken00000000000000000000000";
const FORWARDED_FOR: &str = "203.0.113.7, 198.51.100.2, 10.0.0.1";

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

fn v1_request(uri: &str, authorization: &str) -> axum::http::request::Builder {
    Request::post(uri)
        .header("Authorization", authorization)
        .header("Content-Type", "application/json")
        .header("User-Agent", "posthog-rs/1.0.0")
        .header("X-Forwarded-For", FORWARDED_FOR)
        .header(POSTHOG_SDK_INFO, "posthog-rs/1.0.0")
        .header(POSTHOG_ATTEMPT, "1")
        .header(POSTHOG_REQUEST_TIMESTAMP, "2025-07-01T11:00:00Z")
}

fn with_credentials(request: axum::http::request::Builder) -> axum::http::request::Builder {
    request
        .header("Authorization", format!("Bearer {PERSONAL_API_KEY}"))
        .header("Cookie", format!("session={COOKIE_VALUE}"))
        .header("X-Forwarded-For", FORWARDED_FOR)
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

fn v1_with_all_headers(uri: &str, authorization: &str) -> Request<Body> {
    v1_request(uri, authorization)
        .header(POSTHOG_REQUEST_ID, "0195ea43-5a3c-7c3a-8f2e-1b2c3d4e5f60")
        .body(Body::from("{}"))
        .unwrap()
}

fn v1_key_in_query() -> String {
    format!("{CAPTURE_V1_PATH}?api_key={PERSONAL_API_KEY}")
}

async fn logs_for_request(mode: CaptureMode, request: Request<Body>) -> String {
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
    output
}

#[rstest]
#[case::v0_event(CaptureMode::Events, v0_event_request("phc_log_redaction_token"))]
#[case::v0_accepted_token(CaptureMode::Events, v0_event_request(LEGACY_PERSONAL_API_KEY))]
#[case::otel(CaptureMode::Ai, otel_request())]
#[case::v1_rejected_token(
    CaptureMode::Events,
    v1_with_all_headers(CAPTURE_V1_PATH, &format!("Bearer {PERSONAL_API_KEY}"))
)]
#[case::v1_accepted_token(
    CaptureMode::Events,
    v1_with_all_headers(CAPTURE_V1_PATH, &format!("Bearer {LEGACY_PERSONAL_API_KEY}"))
)]
#[case::v1_query_on_header_error(
    CaptureMode::Events,
    v1_request(&v1_key_in_query(), "Bearer phc_log_redaction_token")
        .body(Body::from("{}"))
        .unwrap()
)]
#[case::v1_query_on_request_error(
    CaptureMode::Events,
    v1_with_all_headers(&v1_key_in_query(), "Bearer phc_log_redaction_token")
)]
#[tokio::test]
async fn request_credentials_stay_out_of_logs(
    #[case] mode: CaptureMode,
    #[case] request: Request<Body>,
) {
    let output = logs_for_request(mode, request).await;
    for secret in [PERSONAL_API_KEY, LEGACY_PERSONAL_API_KEY, COOKIE_VALUE] {
        assert!(
            !output.contains(secret),
            "{secret} appears in the logs:\n{output}"
        );
    }
}

#[rstest]
#[case::v0_event(CaptureMode::Events, v0_event_request(PROJECT_TOKEN))]
#[case::v1_header_error(
    CaptureMode::Events,
    v1_request(CAPTURE_V1_PATH, &format!("Bearer {PROJECT_TOKEN}"))
        .body(Body::from("{}"))
        .unwrap()
)]
#[case::v1_request_error(
    CaptureMode::Events,
    v1_with_all_headers(CAPTURE_V1_PATH, &format!("Bearer {PROJECT_TOKEN}"))
)]
#[tokio::test]
async fn sender_attribution_appears_in_logs(
    #[case] mode: CaptureMode,
    #[case] request: Request<Body>,
) {
    let output = logs_for_request(mode, request).await;
    for field in [
        format!("\"token\":\"{PROJECT_TOKEN}\""),
        format!("\"forwarded_for\":\"{FORWARDED_FOR}\""),
    ] {
        assert!(
            output.contains(&field),
            "{field} is missing from the logs:\n{output}"
        );
    }
}
