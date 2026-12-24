use std::{collections::HashMap, fs, sync::Arc, time::Duration};

use axum::{body::Body, http::Request};
use chrono::{DateTime, Utc};
use common_ingestion_response::{HEADER as ITEM_RESULTS_HEADER, VERSION as ITEM_RESULTS_VERSION};
use common_redis::MockRedisClient;
use common_types::error_tracking::FrameId;
use cymbal::{
    app_context::AppContext,
    core::code_variables::REDACTED,
    error::UnhandledError,
    fingerprinting::{Fingerprint, FingerprintVersion},
    frames::Frame,
    modes::processing::{
        lane::LANE_HEADER,
        team_db_slots::{acquire_connection, ConnectionLimits, SlotAdmission},
        ProcessingConfig,
    },
    router::get_router,
    symbolication::symbol_store::saving::SymbolSetRecord,
    types::{
        event::AnyEvent, Exception, ExceptionList, Mechanism, ProcessedExceptionProperties,
        Stacktrace,
    },
};
use cymbal_proto::cymbal::resolution::v1::ErrorKind;
use insta::assert_json_snapshot;
use mockall::predicate;
use posthog_symbol_data::{write_symbol_data, SourceAndMap};
use reqwest::StatusCode;
use serde::{de::DeserializeOwned, Deserialize};
use serde_json::{json, Value as JsonValue};
use sqlx::{
    postgres::{PgConnectOptions, PgPoolOptions},
    PgPool,
};
use tower::ServiceExt;
use uuid::Uuid;

use crate::utils::MockS3Client;

mod common;
mod utils;

const STORAGE_BUCKET: &str = "test-bucket";

// Test helper functions to build test data using cymbal types

fn make_event(exceptions: Vec<Exception>) -> AnyEvent {
    make_event_with_options(exceptions, None, Some(false))
}

fn make_event_with_options(
    exceptions: Vec<Exception>,
    fingerprint: Option<&str>,
    handled: Option<bool>,
) -> AnyEvent {
    let mut properties = json!({
        "$exception_list": exceptions,
        // Always set handled to avoid serialization issues with None -> null
        "$exception_handled": handled.unwrap_or(false),
    });

    if let Some(fp) = fingerprint {
        properties["$exception_fingerprint"] = json!(fp);
    }

    AnyEvent {
        uuid: Uuid::now_v7(),
        event: "$exception".to_string(),
        team_id: 1,
        timestamp: "2024-01-01T00:00:00Z".to_string(),
        properties,
        others: HashMap::new(),
    }
}

fn make_exception(exception_type: &str, message: &str) -> Exception {
    Exception {
        exception_id: None,
        exception_type: exception_type.to_string(),
        exception_message: message.to_string(),
        mechanism: None,
        module: None,
        thread_id: None,
        stack: None,
    }
}

fn make_exception_with_stack(exception_type: &str, message: &str, frames: Vec<Frame>) -> Exception {
    Exception {
        exception_id: None,
        exception_type: exception_type.to_string(),
        exception_message: message.to_string(),
        mechanism: None,
        module: None,
        thread_id: None,
        stack: Some(Stacktrace::Resolved { frames }),
    }
}

fn make_frame_js(name: &str) -> Frame {
    Frame {
        frame_id: FrameId::new(Uuid::now_v7().to_string(), 1, 0),
        mangled_name: name.to_string(),
        resolved_name: Some(name.to_string()),
        source: None,
        line: None,
        column: None,
        module: None,
        in_app: true,
        resolved: true,
        lang: "javascript".to_string(),
        resolve_failure: None,

        synthetic: false,
        suspicious: false,
        junk_drawer: None,
        code_variables: None,
        context: None,
    }
}

fn make_frame_ts(name: &str) -> Frame {
    Frame {
        frame_id: FrameId::new(Uuid::now_v7().to_string(), 1, 0),
        mangled_name: name.to_string(),
        resolved_name: Some(name.to_string()),
        source: None,
        line: None,
        column: None,
        module: None,
        in_app: true,
        resolved: true,
        lang: "typescript".to_string(),
        resolve_failure: None,

        synthetic: false,
        suspicious: false,
        junk_drawer: None,
        code_variables: None,
        context: None,
    }
}

fn frame_at(mut frame: Frame, source: &str, line: u32, column: u32) -> Frame {
    frame.source = Some(source.to_string());
    frame.line = Some(line);
    frame.column = Some(column);
    frame
}

// Response structs

#[derive(Deserialize)]
struct SuccessResponse(Vec<Option<AnyEvent>>);

impl SuccessResponse {
    fn take_properties(self) -> ProcessedExceptionProperties {
        let event = self.0.first().expect("Should have at least one event");
        serde_json::from_value(event.as_ref().unwrap().properties.clone())
            .expect("Should deserialize properties")
    }

    fn first_event(&self) -> &Option<AnyEvent> {
        self.0.first().expect("Should have at least one event")
    }
}

// Test helper

struct TestHarness {
    db: PgPool,
}

impl TestHarness {
    fn new(db: PgPool) -> Self {
        Self { db }
    }

    fn create_s3_mock() -> MockS3Client {
        let mut s3_client = MockS3Client::new();
        s3_client
            .expect_ping_bucket()
            .with(predicate::eq(STORAGE_BUCKET.to_string()))
            .returning(|_| Ok(()));
        s3_client
    }

    async fn post_events<T: DeserializeOwned>(&self, events: Vec<AnyEvent>) -> (StatusCode, T) {
        utils::get_response(
            self.db.clone(),
            STORAGE_BUCKET.to_string(),
            || {
                Request::builder()
                    .method("POST")
                    .header("content-type", "application/json")
                    .uri("/process")
                    .body(Body::from(serde_json::to_vec(&events).unwrap()))
                    .unwrap()
            },
            Arc::new(Self::create_s3_mock()),
        )
        .await
    }

    async fn post_events_with_remote_resolution<T: DeserializeOwned>(
        &self,
        events: Vec<AnyEvent>,
        addr: std::net::SocketAddr,
    ) -> (StatusCode, T) {
        utils::get_response_with_config(
            self.db.clone(),
            STORAGE_BUCKET.to_string(),
            || {
                Request::builder()
                    .method("POST")
                    .header("content-type", "application/json")
                    .uri("/process")
                    .body(Body::from(serde_json::to_vec(&events).unwrap()))
                    .unwrap()
            },
            Arc::new(MockS3Client::new()),
            |config| {
                config.remote_resolution_host = "127.0.0.1".to_string();
                config.remote_resolution_port = addr.port();
                config.resolver.internal_api_secret = "test-secret".to_string();
                // Snapshot-required routing: give the pool a small retry
                // budget with fast backoff so the first Subscribe tick can
                // populate the load snapshot before we give up.
                config.remote_resolution_max_retries = 3;
                config.remote_resolution_retry_backoff_ms = 25;
                config.remote_resolution_retry_max_backoff_ms = 100;
                // Fast tick so the snapshot arrives within the first retry
                // window even when the stub server runs at default cadence.
                config.remote_resolution_subscribe_tick_hint_ms = 25;
                config.remote_resolution_dns_refresh_secs = 3600;
            },
        )
        .await
    }

    async fn post_body(
        &self,
        item_results: bool,
        body: JsonValue,
        configure: impl FnOnce(&mut ProcessingConfig),
    ) -> (StatusCode, JsonValue) {
        let (status, response) = utils::get_raw_response_with_config(
            self.db.clone(),
            STORAGE_BUCKET.to_string(),
            || {
                let mut request = Request::builder()
                    .method("POST")
                    .header("content-type", "application/json")
                    .uri("/process");
                if item_results {
                    request = request.header(ITEM_RESULTS_HEADER, ITEM_RESULTS_VERSION);
                }
                request
                    .body(Body::from(serde_json::to_vec(&body).unwrap()))
                    .unwrap()
            },
            Arc::new(Self::create_s3_mock()),
            configure,
        )
        .await;
        // A rejected body is plain text, not JSON.
        let response = serde_json::from_str(&response).unwrap_or(JsonValue::String(response));
        (status, response)
    }

    async fn post_event<T: DeserializeOwned>(&self, event: &AnyEvent) -> (StatusCode, T) {
        self.post_events(vec![event.clone()]).await
    }

    async fn post_event_with_config<T: DeserializeOwned>(
        &self,
        event: &AnyEvent,
        configure: impl FnOnce(&mut ProcessingConfig),
    ) -> (StatusCode, T) {
        utils::get_response_with_config(
            self.db.clone(),
            STORAGE_BUCKET.to_string(),
            || {
                Request::builder()
                    .method("POST")
                    .header("content-type", "application/json")
                    .uri("/process")
                    .body(Body::from(serde_json::to_vec(&vec![event]).unwrap()))
                    .unwrap()
            },
            Arc::new(Self::create_s3_mock()),
            configure,
        )
        .await
    }

    async fn post_raw_string(&self, json: &[u8]) -> (StatusCode, String) {
        utils::get_raw_response(
            self.db.clone(),
            STORAGE_BUCKET.to_string(),
            || {
                Request::builder()
                    .method("POST")
                    .header("content-type", "application/json")
                    .uri("/process")
                    .body(Body::from(json.to_vec()))
                    .unwrap()
            },
            Arc::new(Self::create_s3_mock()),
        )
        .await
    }

    async fn suppress_issue(&self, issue_id: Uuid) {
        sqlx::query("UPDATE posthog_errortrackingissue SET status = 'suppressed' WHERE id = $1")
            .bind(issue_id)
            .execute(&self.db)
            .await
            .expect("Should update issue status");
    }

    async fn resolve(&self, issue_id: Uuid, resolved_until: &str) {
        sqlx::query(
            "UPDATE posthog_errortrackingissue SET status = 'resolved', resolved_at = NOW(), resolved_until = $2 WHERE id = $1",
        )
        .bind(issue_id)
        .bind(resolved_until)
        .execute(&self.db)
        .await
        .expect("Should resolve issue");
    }

    async fn issue_status_and_latest_release(&self, issue_id: Uuid) -> (String, Option<Uuid>) {
        sqlx::query_as(
            "SELECT status, latest_release_id FROM posthog_errortrackingissue WHERE id = $1",
        )
        .bind(issue_id)
        .fetch_one(&self.db)
        .await
        .expect("Issue should exist")
    }

    async fn insert_release(&self, version: &str, created_at: DateTime<Utc>) -> Uuid {
        let id = Uuid::now_v7();
        sqlx::query(
            "INSERT INTO posthog_errortrackingrelease (id, team_id, hash_id, created_at, version, project) VALUES ($1, 1, $2, $3, $4, 'my-app')",
        )
        .bind(id)
        .bind(format!("hash-{version}"))
        .bind(created_at)
        .bind(version)
        .execute(&self.db)
        .await
        .expect("Release should be inserted");
        id
    }

    async fn get_issue_id(&self) -> Uuid {
        let row: (Uuid,) =
            sqlx::query_as("SELECT id FROM posthog_errortrackingissue WHERE team_id = 1")
                .fetch_one(&self.db)
                .await
                .expect("Issue should exist");
        row.0
    }

    async fn post_event_with_s3<T: DeserializeOwned>(
        &self,
        event: &AnyEvent,
        s3_client: Arc<MockS3Client>,
    ) -> (StatusCode, T) {
        utils::get_response(
            self.db.clone(),
            STORAGE_BUCKET.to_string(),
            || {
                Request::builder()
                    .method("POST")
                    .header("content-type", "application/json")
                    .uri("/process")
                    .body(Body::from(serde_json::to_vec(&vec![event]).unwrap()))
                    .unwrap()
            },
            s3_client,
        )
        .await
    }
}

// Helper to load static event files
fn load_static_event(filename: &str) -> AnyEvent {
    let path = format!("tests/static/events/{}.json", filename);
    let content = fs::read_to_string(&path).unwrap_or_else(|_| panic!("Failed to read {}", path));
    serde_json::from_str(&content).unwrap_or_else(|_| panic!("Failed to parse {}", path))
}

// Helper to load sourcemap from static files
fn get_sourcemap(chunk_id: &str) -> Result<Option<bytes::Bytes>, UnhandledError> {
    let Ok(minified_source) = fs::read_to_string(format!("tests/static/sourcemaps/{chunk_id}.js"))
    else {
        return Ok(None);
    };

    let Ok(sourcemap) = fs::read_to_string(format!("tests/static/sourcemaps/{chunk_id}.js.map"))
    else {
        return Ok(None);
    };

    let symbol_data = write_symbol_data(SourceAndMap {
        minified_source,
        sourcemap,
    })
    .map_err(|e| UnhandledError::Other(e.to_string()))?;

    Ok(Some(bytes::Bytes::from(symbol_data)))
}

// Helper to insert symbol set records in the database
async fn insert_symbol_set_record(db: &PgPool, team_id: i32, chunk_id: &str) {
    let mut record = SymbolSetRecord {
        id: Uuid::now_v7(),
        team_id,
        set_ref: chunk_id.to_string(),
        storage_ptr: Some(chunk_id.to_string()),
        failure_reason: None,
        created_at: Utc::now(),
        content_hash: Some("fake-hash".to_string()),
        last_used: Some(Utc::now()),
    };
    record.save(db).await.expect("Failed to insert record");
}

async fn insert_severity_rule(db: &PgPool, severity: &str, bytecode: JsonValue) {
    sqlx::query(
        r#"
        INSERT INTO posthog_errortrackingseverityrule
            (id, team_id, filters, bytecode, severity, order_key, created_at, updated_at)
        VALUES ($1, 1, '{}'::jsonb, $2, $3, 0, NOW(), NOW())
        "#,
    )
    .bind(Uuid::now_v7())
    .bind(bytecode)
    .bind(severity)
    .execute(db)
    .await
    .expect("Severity rule should be inserted");
}

// Helper to extract exception list from response
fn extract_exception_list(response: &SuccessResponse) -> ExceptionList {
    let event = response.first_event();
    let props: ProcessedExceptionProperties =
        serde_json::from_value(event.as_ref().unwrap().properties.clone())
            .expect("Should deserialize properties");
    props.exception_list().clone()
}

// Tests

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn invalid_request_returns_400(db: PgPool) {
    let harness = TestHarness::new(db);

    let (status, body) = harness.post_raw_string(b"{}").await;

    assert!(status.is_client_error());
    assert!(
        body.contains("invalid type") || body.contains("expected"),
        "Expected deserialization error, got: {}",
        body
    );
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn empty_exception_list_returns_event_with_error(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut input = make_event(vec![]);
    input.properties["$adaptive_ingestion_over_issue_line"] = json!(true);

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;

    // Empty exception list returns success with error embedded in the event
    assert!(status.is_success());
    assert_eq!(body.0.len(), 1);
    let event = body.first_event().as_ref().unwrap();
    assert!(event
        .properties
        .get("$adaptive_ingestion_over_issue_line")
        .is_none());
    let errors: Vec<String> =
        serde_json::from_value(event.properties.get("$cymbal_errors").unwrap().clone()).unwrap();
    assert!(errors.iter().any(|e| e.contains("Empty exception list")));
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn new_issue_only_infers_confident_severity_without_overwriting_existing_severity(
    db: PgPool,
) {
    let harness = TestHarness::new(db);
    let exception = make_exception_with_stack(
        "Error",
        "test error message",
        vec![frame_at(make_frame_js("handleClick"), "src/app.js", 42, 10)],
    );
    let mut input = make_event(vec![exception]);

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;

    assert!(status.is_success(), "Expected success, got {:?}", status);
    let event: ProcessedExceptionProperties = body.take_properties();
    assert!(!event.fingerprint().is_empty());
    assert_eq!(event.types(), ["Error"]);
    assert_eq!(event.values(), ["test error message"]);
    assert_eq!(harness.get_issue_id().await, event.issue_id());
    let severity: Option<String> =
        sqlx::query_scalar("SELECT severity FROM posthog_errortrackingissue WHERE id = $1")
            .bind(event.issue_id())
            .fetch_one(&harness.db)
            .await
            .expect("Issue should have severity");
    assert_eq!(severity, None);

    sqlx::query("UPDATE posthog_errortrackingissue SET severity = 'low' WHERE id = $1")
        .bind(event.issue_id())
        .execute(&harness.db)
        .await
        .expect("Issue severity should update");
    input.properties["$exception_level"] = json!("fatal");
    let (status, _): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success(), "Expected success, got {:?}", status);
    let severity: Option<String> =
        sqlx::query_scalar("SELECT severity FROM posthog_errortrackingissue WHERE id = $1")
            .bind(event.issue_id())
            .fetch_one(&harness.db)
            .await
            .expect("Issue should keep severity");
    assert_eq!(severity.as_deref(), Some("low"));
}

async fn wait_until_postgres_blocks_on(db: &PgPool, blocking_pid: i32) {
    loop {
        let blocked: bool = sqlx::query_scalar(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() \
             AND $1 = ANY(pg_blocking_pids(pid)))",
        )
        .bind(blocking_pid)
        .fetch_one(db)
        .await
        .unwrap();
        if blocked {
            return;
        }
    }
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn issue_receipt_reopens_after_sweep_wins_issue_lock(db: PgPool) {
    use std::time::Duration;

    let harness = TestHarness::new(db.clone());
    let mut input = make_event(vec![make_exception("TypeError", "cannot read property")]);
    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let issue_id = body.take_properties().issue_id();
    let receipt: Option<DateTime<Utc>> =
        sqlx::query_scalar("SELECT last_received_at FROM posthog_errortrackingissue WHERE id = $1")
            .bind(issue_id)
            .fetch_one(&db)
            .await
            .unwrap();
    assert_eq!(receipt, None);

    let mut sweep = db.begin().await.unwrap();
    let sweep_pid: i32 = sqlx::query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut *sweep)
        .await
        .unwrap();
    sqlx::query("UPDATE posthog_errortrackingissue SET status = 'resolved' WHERE id = $1")
        .bind(issue_id)
        .execute(&mut *sweep)
        .await
        .unwrap();

    input.uuid = Uuid::now_v7();
    let request = harness.post_event_with_config::<SuccessResponse>(&input, |config| {
        config.issue_receipts_enabled = true
    });
    tokio::pin!(request);
    tokio::select! {
        result = &mut request => panic!("ingestion returned {} without taking the issue lock", result.0),
        locked = tokio::time::timeout(Duration::from_secs(10), wait_until_postgres_blocks_on(&db, sweep_pid)) => {
            locked.expect("receipt must wait for the sweep's issue lock");
        }
    }
    let sweep_commit_starts_at: DateTime<Utc> = sqlx::query_scalar("SELECT clock_timestamp()")
        .fetch_one(&mut *sweep)
        .await
        .unwrap();
    sweep.commit().await.unwrap();
    let (status, body) = request.await;
    assert!(status.is_success());
    assert_eq!(body.take_properties().issue_id(), issue_id);

    let (status, receipt): (String, DateTime<Utc>) = sqlx::query_as(
        "SELECT status, last_received_at FROM posthog_errortrackingissue WHERE id = $1",
    )
    .bind(issue_id)
    .fetch_one(&db)
    .await
    .unwrap();
    assert_eq!(status, "active");
    assert!(receipt >= sweep_commit_starts_at);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn issue_receipt_already_fresh_does_not_take_the_issue_lock(db: PgPool) {
    let harness = TestHarness::new(db.clone());
    let mut input = make_event(vec![make_exception("TypeError", "cannot read property")]);
    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let issue_id = body.take_properties().issue_id();
    let receipt: DateTime<Utc> = sqlx::query_scalar(
        "UPDATE posthog_errortrackingissue SET last_received_at = clock_timestamp() WHERE id = $1 RETURNING last_received_at",
    ).bind(issue_id).fetch_one(&db).await.unwrap();
    let mut lock = db.begin().await.unwrap();
    sqlx::query("SELECT id FROM posthog_errortrackingissue WHERE id = $1 FOR UPDATE")
        .bind(issue_id)
        .execute(&mut *lock)
        .await
        .unwrap();

    input.uuid = Uuid::now_v7();
    let (status, body) = tokio::time::timeout(
        std::time::Duration::from_secs(10),
        harness.post_event_with_config::<SuccessResponse>(&input, |config| {
            config.issue_receipts_enabled = true
        }),
    )
    .await
    .expect("a fresh receipt must not wait for the issue lock");
    assert!(status.is_success());
    assert_eq!(body.take_properties().issue_id(), issue_id);
    lock.rollback().await.unwrap();
    let last_received_at: DateTime<Utc> =
        sqlx::query_scalar("SELECT last_received_at FROM posthog_errortrackingissue WHERE id = $1")
            .bind(issue_id)
            .fetch_one(&db)
            .await
            .unwrap();
    assert_eq!(last_received_at, receipt);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn issue_receipt_failure_fails_the_process_request(db: PgPool) {
    let harness = TestHarness::new(db.clone());
    let mut input = make_event(vec![make_exception("TypeError", "cannot read property")]);
    let (status, _): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());

    sqlx::query(
        "ALTER TABLE posthog_errortrackingissue ADD CONSTRAINT reject_receipt CHECK (last_received_at IS NULL)",
    )
    .execute(&db)
    .await
    .unwrap();
    input.uuid = Uuid::now_v7();
    let (status, _) = harness
        .post_body(true, json!([input]), |config| {
            config.issue_receipts_enabled = true
        })
        .await;
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn issue_receipt_relinks_when_the_issue_disappears_after_lookup(db: PgPool) {
    let harness = TestHarness::new(db.clone());
    let mut input = make_event(vec![make_exception("TypeError", "cannot read property")]);
    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let issue_id = body.take_properties().issue_id();

    let mut deletion = db.begin().await.unwrap();
    let deletion_pid: i32 = sqlx::query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut *deletion)
        .await
        .unwrap();
    sqlx::query("DELETE FROM posthog_errortrackingissuefingerprintv2 WHERE issue_id = $1")
        .bind(issue_id)
        .execute(&mut *deletion)
        .await
        .unwrap();
    sqlx::query("DELETE FROM posthog_errortrackingissue WHERE id = $1")
        .bind(issue_id)
        .execute(&mut *deletion)
        .await
        .unwrap();

    input.uuid = Uuid::now_v7();
    let request = harness.post_event_with_config::<SuccessResponse>(&input, |config| {
        config.issue_receipts_enabled = true
    });
    tokio::pin!(request);
    tokio::select! {
        result = &mut request => panic!("ingestion returned {} without waiting for deletion", result.0),
        locked = tokio::time::timeout(std::time::Duration::from_secs(10), wait_until_postgres_blocks_on(&db, deletion_pid)) => {
            locked.expect("receipt must wait for the issue deletion");
        }
    }
    deletion.commit().await.unwrap();
    let (status, body) = request.await;
    assert!(status.is_success());
    let replacement = body.take_properties().issue_id();
    assert_ne!(replacement, issue_id);
    let has_receipt: bool = sqlx::query_scalar(
        "SELECT last_received_at IS NOT NULL FROM posthog_errortrackingissue WHERE id = $1",
    )
    .bind(replacement)
    .fetch_one(&db)
    .await
    .unwrap();
    assert!(has_receipt);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn issue_receipt_tracking_does_not_depend_on_project_settings(db: PgPool) {
    sqlx::query("DROP TABLE posthog_errortrackingsettings")
        .execute(&db)
        .await
        .unwrap();
    let harness = TestHarness::new(db.clone());
    let input = make_event(vec![make_exception("TypeError", "cannot read property")]);
    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&input, |config| config.issue_receipts_enabled = true)
        .await;
    assert!(status.is_success());
    let has_receipt: bool = sqlx::query_scalar(
        "SELECT last_received_at IS NOT NULL FROM posthog_errortrackingissue WHERE id = $1",
    )
    .bind(body.take_properties().issue_id())
    .fetch_one(&db)
    .await
    .unwrap();
    assert!(has_receipt);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn issue_receipt_write_dependency_error_returns_503(db: PgPool) {
    let harness = TestHarness::new(db.clone());
    let mut input = make_event(vec![make_exception("TypeError", "cannot read property")]);
    let (status, _): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    sqlx::raw_sql(
        "CREATE FUNCTION unavailable_receipt_write() RETURNS trigger LANGUAGE plpgsql AS $$
         BEGIN RAISE SQLSTATE '08006' USING MESSAGE = 'database unavailable'; END $$;
         CREATE TRIGGER unavailable_receipt_write BEFORE UPDATE OF last_received_at
             ON posthog_errortrackingissue FOR EACH ROW EXECUTE FUNCTION unavailable_receipt_write();",
    ).execute(&db).await.unwrap();
    input.uuid = Uuid::now_v7();
    let (status, _) = harness
        .post_body(true, json!([input]), |config| {
            config.issue_receipts_enabled = true
        })
        .await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn severity_rule_overrides_inference_only_for_new_issue(db: PgPool) {
    let harness = TestHarness::new(db);
    insert_severity_rule(&harness.db, "critical", json!(["_H", 1, 29, 38])).await;
    let mut input = make_event_with_options(
        vec![make_exception("TypeError", "cannot read property")],
        Some("severity-rule"),
        Some(false),
    );
    input.properties["$exception_level"] = json!("error");

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let issue_id = body.take_properties().issue_id();
    let initial_severity: Option<String> =
        sqlx::query_scalar("SELECT severity FROM posthog_errortrackingissue WHERE id = $1")
            .bind(issue_id)
            .fetch_one(&harness.db)
            .await
            .unwrap();
    assert_eq!(initial_severity.as_deref(), Some("critical"));

    sqlx::query("UPDATE posthog_errortrackingissue SET severity = 'low' WHERE id = $1")
        .bind(issue_id)
        .execute(&harness.db)
        .await
        .unwrap();
    let (status, _): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let existing_severity: Option<String> =
        sqlx::query_scalar("SELECT severity FROM posthog_errortrackingissue WHERE id = $1")
            .bind(issue_id)
            .fetch_one(&harness.db)
            .await
            .unwrap();
    assert_eq!(existing_severity.as_deref(), Some("low"));
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn issue_severity_property_controls_only_new_issues_and_falls_back_when_invalid(db: PgPool) {
    let harness = TestHarness::new(db);
    insert_severity_rule(&harness.db, "critical", json!(["_H", 1, 29, 38])).await;
    let mut input = make_event_with_options(
        vec![make_exception("TypeError", "cannot read property")],
        Some("issue-severity-property"),
        Some(false),
    );
    input.properties["$exception_level"] = json!("fatal");
    input.properties["$issue_severity"] = json!("HIGH");

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let event = body.take_properties();
    let issue_id = event.issue_id();
    assert_eq!(
        event.properties().get("$issue_severity"),
        Some(&json!("high"))
    );
    let initial_severity: Option<String> =
        sqlx::query_scalar("SELECT severity FROM posthog_errortrackingissue WHERE id = $1")
            .bind(issue_id)
            .fetch_one(&harness.db)
            .await
            .unwrap();
    assert_eq!(initial_severity.as_deref(), Some("high"));

    sqlx::query("UPDATE posthog_errortrackingissue SET severity = 'low' WHERE id = $1")
        .bind(issue_id)
        .execute(&harness.db)
        .await
        .unwrap();
    let (status, _): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let existing_severity: Option<String> =
        sqlx::query_scalar("SELECT severity FROM posthog_errortrackingissue WHERE id = $1")
            .bind(issue_id)
            .fetch_one(&harness.db)
            .await
            .unwrap();
    assert_eq!(existing_severity.as_deref(), Some("low"));

    input.properties["$exception_fingerprint"] = json!("invalid-issue-severity");
    input.properties["$issue_severity"] = json!("urgent");
    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let invalid_event = body.take_properties();
    assert_eq!(
        invalid_event.properties().get("$issue_severity"),
        Some(&json!("urgent"))
    );
    let invalid_issue_id = invalid_event.issue_id();
    let fallback_severity: Option<String> =
        sqlx::query_scalar("SELECT severity FROM posthog_errortrackingissue WHERE id = $1")
            .bind(invalid_issue_id)
            .fetch_one(&harness.db)
            .await
            .unwrap();
    assert_eq!(fallback_severity.as_deref(), Some("critical"));
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn unmatched_severity_rule_preserves_inference(db: PgPool) {
    let harness = TestHarness::new(db);
    insert_severity_rule(&harness.db, "low", json!(["_H", 1, 30, 38])).await;
    let mut input = make_event(vec![make_exception("TypeError", "cannot read property")]);
    input.properties["$exception_level"] = json!("fatal");

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());
    let issue_id = body.take_properties().issue_id();
    let severity: Option<String> =
        sqlx::query_scalar("SELECT severity FROM posthog_errortrackingissue WHERE id = $1")
            .bind(issue_id)
            .fetch_one(&harness.db)
            .await
            .unwrap();
    assert_eq!(severity.as_deref(), Some("critical"));
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn processed_properties_wire_shape_is_stable(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut input = make_event_with_options(
        vec![make_exception("TypeError", "cannot read property")],
        Some("wire-contract"),
        Some(false),
    );
    input.properties["$issue_name"] = json!("Custom issue name");
    input.properties["$issue_description"] = json!("Custom issue description");
    input.properties["$debug_images"] = json!([{
        "debug_id": "67e9247c-814e-392b-a027-dbde6748fcbf",
        "image_addr": "0x100000000",
        "image_vmaddr": "0x0",
        "image_size": 4096,
        "code_file": "ExampleApp",
        "type": "macho",
        "arch": "arm64"
    }]);
    input.properties["custom_property"] = json!({"nested": true});

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;

    assert!(status.is_success());
    let properties = &body.first_event().as_ref().unwrap().properties;
    assert_json_snapshot!("processed_properties_wire_shape", properties, {
        ".$exception_list[].id" => "REDACTED",
        ".$exception_issue_id" => "REDACTED",
    });
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn uses_client_fingerprint_override(db: PgPool) {
    let harness = TestHarness::new(db);
    let input = make_event_with_options(
        vec![make_exception("TypeError", "cannot read property")],
        Some("custom-fingerprint"),
        None,
    );

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;

    let event = body.take_properties();
    assert!(status.is_success());
    assert_eq!(event.fingerprint(), "custom-fingerprint");
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn replaces_null_bytes_in_client_supplied_fields(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut input = make_event_with_options(vec![], Some("custom\u{0000}fingerprint"), None);
    input.properties["$exception_list"] = json!([{
        "type": "SIGSEGV",
        "value": "segmentation fault",
        "stacktrace": {
            "type": "raw",
            "frames": [{
                "platform": "native",
                "instruction_addr": "0x7f00000014a8",
                "image_addr": "0x7f0000000000"
            }]
        }
    }]);
    input.properties["$debug_images"] = json!([{
        "debug_id": "debug\u{0000}id",
        "image_addr": "0x7f0000000000",
        "image_size": 1048576
    }]);
    input.properties["$issue_name"] = json!("Custom\u{0000}name");
    input.properties["$issue_description"] = json!("Custom\u{0000}description");

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;

    assert!(status.is_success());
    let event = body.take_properties();
    assert_eq!(event.fingerprint(), "custom\u{FFFD}fingerprint");
    let (name, description): (Option<String>, Option<String>) =
        sqlx::query_as("SELECT name, description FROM posthog_errortrackingissue WHERE id = $1")
            .bind(event.issue_id())
            .fetch_one(&harness.db)
            .await
            .unwrap();
    assert_eq!(name.as_deref(), Some("Custom\u{FFFD}name"));
    assert_eq!(description.as_deref(), Some("Custom\u{FFFD}description"));
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn same_fingerprint_returns_same_issue(db: PgPool) {
    let harness = TestHarness::new(db);
    let input = make_event(vec![make_exception_with_stack(
        "Error",
        "test error",
        vec![frame_at(make_frame_js("foo"), "src/test.js", 10, 5)],
    )]);

    let (_, body1): (_, SuccessResponse) = harness.post_event(&input).await;
    let (_, body2): (_, SuccessResponse) = harness.post_event(&input).await;
    let event1 = body1.take_properties();
    let event2 = body2.take_properties();

    assert_eq!(event1.fingerprint(), event2.fingerprint());
    assert_eq!(event1.issue_id(), event2.issue_id());
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn a_batch_takes_one_team_db_slot_per_new_fingerprint(db: PgPool) {
    let distinct: Vec<AnyEvent> = (0..4)
        .map(|i| make_event(vec![make_exception(&format!("FloodError{i}"), "new value")]))
        .collect();
    let copies: Vec<AnyEvent> = (0..4)
        .map(|_| make_event(vec![make_exception("RepeatedError", "same value")]))
        .collect();

    for (events, expected_hot, message) in [
        (
            distinct,
            true,
            "four new fingerprints in one batch did not take more than one slot",
        ),
        (
            copies,
            false,
            "four copies of one new fingerprint took more than one slot",
        ),
    ] {
        let ctx = utils::build_context(
            db.clone(),
            STORAGE_BUCKET.to_string(),
            Arc::new(TestHarness::create_s3_mock()),
            |config| {
                config.team_db_slots_mode = "shadow".to_string();
                config.team_db_slots = 1;
                config.team_hot_window_secs = 3600;
            },
        )
        .await;
        let request = Request::builder()
            .method("POST")
            .header("content-type", "application/json")
            .uri("/process")
            .body(Body::from(serde_json::to_vec(&events).unwrap()))
            .unwrap();

        let response = get_router(ctx.clone()).oneshot(request).await.unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let slots = ctx
            .team_db_slots
            .as_ref()
            .expect("shadow mode builds the slots");
        assert_eq!(slots.is_hot(1), expected_hot, "{message}");
    }
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn a_batch_over_its_shadow_budget_still_links_every_event(db: PgPool) {
    let harness = TestHarness::new(db);
    let input = make_event(vec![make_exception("Error", "a slow batch")]);

    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&input, |config| {
            config.main_lane_budget_mode = "shadow".to_string();
            config.main_lane_budget_ms = 1;
        })
        .await;

    assert_eq!(status, StatusCode::OK);
    assert!(
        body.first_event().is_some(),
        "shadow mode dropped the event"
    );
    assert!(!body.take_properties().issue_id().is_nil());
}

fn lane_request(events: &[AnyEvent], lane: &str) -> Request<Body> {
    Request::builder()
        .method("POST")
        .header("content-type", "application/json")
        .header(ITEM_RESULTS_HEADER, ITEM_RESULTS_VERSION)
        .header(LANE_HEADER, lane)
        .uri("/process")
        .body(Body::from(serde_json::to_vec(events).unwrap()))
        .unwrap()
}

async fn item_results(response: axum::response::Response) -> Vec<JsonValue> {
    assert_eq!(response.status(), StatusCode::OK);
    let body = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .unwrap();
    let body: JsonValue = serde_json::from_slice(&body).unwrap();
    body["results"].as_array().unwrap().clone()
}

fn retry_code(result: &JsonValue) -> Option<&str> {
    (result["result"] == "retry").then(|| result["error"]["code"].as_str().unwrap())
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn enforced_slots_shed_new_fingerprints_on_the_main_lane_and_on_overflow_past_the_wait(
    db: PgPool,
) {
    // A 1 ms wait has run out before Linking starts, so every overflow call that has to wait is
    // shed.
    for (case, (lane, overflow_wait_ms, sheds)) in [
        ("redirect", 30_000, true),
        ("consume", 30_000, false),
        ("consume", 1, true),
    ]
    .into_iter()
    .enumerate()
    {
        // A fingerprint that an earlier case created takes no slot, so each case gets new ones.
        let events: Vec<AnyEvent> = (0..4)
            .map(|i| {
                make_event(vec![make_exception(
                    &format!("FloodError{case}-{i}"),
                    "new value",
                )])
            })
            .collect();
        let ctx = utils::build_context(
            db.clone(),
            STORAGE_BUCKET.to_string(),
            Arc::new(TestHarness::create_s3_mock()),
            |config| {
                config.team_db_slots_mode = "enforce".to_string();
                config.team_db_slots = 1;
                config.team_db_slots_overflow_wait_ms = overflow_wait_ms;
            },
        )
        .await;

        let response = get_router(ctx)
            .oneshot(lane_request(&events, lane))
            .await
            .unwrap();
        let results = item_results(response).await;

        let busy = results
            .iter()
            .filter(|result| retry_code(result) == Some("team_busy"))
            .count();
        let linked = results
            .iter()
            .filter(|result| result["result"] == "ok")
            .count();
        assert_eq!(busy + linked, events.len(), "{lane}: {results:?}");
        assert_eq!(busy > 0, sheds, "{lane}: {results:?}");
        assert!(linked > 0, "{lane}: no event took the one slot");
    }
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn a_known_issue_records_a_new_release_while_its_team_has_no_free_slot(db: PgPool) {
    let harness = TestHarness::new(db.clone());
    let base: DateTime<Utc> = "2026-03-01T12:00:00Z".parse().unwrap();
    let older = harness.insert_release("1.0.0", base).await;
    let newer = harness
        .insert_release("2.0.0", base + chrono::Duration::days(2))
        .await;
    let ctx = utils::build_context(
        db.clone(),
        STORAGE_BUCKET.to_string(),
        Arc::new(TestHarness::create_s3_mock()),
        |config| {
            config.team_db_slots_mode = "enforce".to_string();
            config.team_db_slots = 1;
        },
    )
    .await;
    let send = |release| {
        let ctx = ctx.clone();
        async move {
            let event = make_release_event("no-free-slot", Some(release));
            let response = get_router(ctx)
                .oneshot(lane_request(&[event], "redirect"))
                .await
                .unwrap();
            item_results(response).await
        }
    };
    let created = send(older).await;
    assert_eq!(created[0]["result"], "ok", "{created:?}");
    let issue_id = harness.get_issue_id().await;
    let slots = ctx
        .team_db_slots
        .as_deref()
        .expect("enforce mode builds the slots");
    let _held = acquire_connection(
        Some(slots),
        &db,
        1,
        ConnectionLimits {
            deadline: None,
            admission: SlotAdmission::RefuseAtLimit,
        },
    )
    .await
    .unwrap();

    let recorded = send(newer).await;
    assert_eq!(recorded[0]["result"], "ok", "{recorded:?}");
    assert_eq!(
        harness.issue_status_and_latest_release(issue_id).await,
        ("active".to_string(), Some(newer))
    );
    assert!(!slots.is_hot(1));

    harness.resolve(issue_id, "next_occurrence").await;
    let reopened = send(newer).await;
    assert_eq!(retry_code(&reopened[0]), Some("team_busy"), "{reopened:?}");
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn an_enforcing_budget_sheds_events_still_waiting_for_a_connection(
    _: PgPoolOptions,
    connect: PgConnectOptions,
) {
    let db = PgPoolOptions::new()
        .max_connections(1)
        .connect_with(connect)
        .await
        .unwrap();
    let ctx = utils::build_context(
        db.clone(),
        STORAGE_BUCKET.to_string(),
        Arc::new(TestHarness::create_s3_mock()),
        |config| {
            config.main_lane_budget_mode = "enforce".to_string();
            config.main_lane_budget_ms = 1000;
        },
    )
    .await;
    let known = make_event(vec![make_exception("Error", "known")]);
    let results = item_results(
        get_router(ctx.clone())
            .oneshot(lane_request(std::slice::from_ref(&known), "consume"))
            .await
            .unwrap(),
    )
    .await;
    assert_eq!(results[0]["result"], "ok", "{results:?}");

    // A known fingerprint skips Grouping's lookup and waits in Linking. A new one waits in
    // Grouping's lookup.
    let new = make_event(vec![make_exception("Error", "new")]);
    let held = db.acquire().await.unwrap();
    for event in [known, new] {
        let response = get_router(ctx.clone())
            .oneshot(lane_request(&[event], "redirect"))
            .await
            .unwrap();
        let results = item_results(response).await;
        assert_eq!(
            retry_code(&results[0]),
            Some("deadline_exceeded"),
            "{results:?}"
        );
    }
    drop(held);

    let issues: i64 = sqlx::query_scalar("SELECT count(*) FROM posthog_errortrackingissue")
        .fetch_one(&db)
        .await
        .unwrap();
    assert_eq!(issues, 1, "a shed event created an issue");
}

#[sqlx::test(migrations = "./tests/test_migrations")]
#[ignore = "races a real Postgres lock against a wall-clock budget"]
async fn an_event_holding_its_connection_at_the_deadline_still_links(db: PgPool) {
    const BUDGET: Duration = Duration::from_millis(300);
    let ctx = utils::build_context(
        db.clone(),
        STORAGE_BUCKET.to_string(),
        Arc::new(TestHarness::create_s3_mock()),
        |config| {
            config.main_lane_budget_mode = "enforce".to_string();
            config.main_lane_budget_ms = BUDGET.as_millis() as u64;
        },
    )
    .await;
    let event = make_event(vec![make_exception("Error", "holds its connection")]);

    // The lock makes the new issue's insert wait inside Linking, after the event took its
    // connection, until the test commits.
    let mut locker = db.begin().await.unwrap();
    sqlx::query("LOCK TABLE posthog_errortrackingissue IN SHARE ROW EXCLUSIVE MODE")
        .execute(&mut *locker)
        .await
        .unwrap();
    let request = tokio::spawn(get_router(ctx).oneshot(lane_request(&[event], "redirect")));
    loop {
        let waiting: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM pg_locks WHERE NOT granted AND relation = 'posthog_errortrackingissue'::regclass",
        )
        .fetch_one(&db)
        .await
        .unwrap();
        if waiting > 0 {
            break;
        }
        tokio::task::yield_now().await;
    }
    // The insert waits only after the budget started, so a full budget from here passes the
    // deadline while the event holds its connection.
    tokio::time::sleep(BUDGET).await;
    locker.commit().await.unwrap();

    let results = item_results(request.await.unwrap().unwrap()).await;
    assert_eq!(results[0]["result"], "ok", "{results:?}");
    let issues: i64 = sqlx::query_scalar("SELECT count(*) FROM posthog_errortrackingissue")
        .fetch_one(&db)
        .await
        .unwrap();
    assert_eq!(issues, 1);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn suppressed_issue_returns_suppressed_response(db: PgPool) {
    let harness = TestHarness::new(db);
    let input = make_event(vec![make_exception("SuppressedError", "will suppress")]);

    let (_, created): (_, SuccessResponse) = harness.post_event(&input).await;
    let body = created.take_properties();
    let issue_id = body.issue_id();
    harness.suppress_issue(issue_id).await;

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;

    assert!(status.is_success());
    // suppressed events are filtered out entirely
    assert_eq!(body.0.len(), 1);
    assert!(
        body.first_event().is_none(),
        "Suppressed event should not be present"
    );
}

fn make_release_event(fingerprint: &str, release_id: Option<Uuid>) -> AnyEvent {
    let mut event = make_event_with_options(
        vec![make_exception("TypeError", "cannot read property")],
        Some(fingerprint),
        Some(false),
    );
    if let Some(release_id) = release_id {
        event.properties["$release_id"] = json!(release_id.to_string());
    }
    event
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn a_resolved_issue_follows_its_resolve_mode(db: PgPool) {
    let harness = TestHarness::new(db);
    let base: DateTime<Utc> = "2026-03-01T12:00:00Z".parse().unwrap();
    // The test schema stores a release's `created_at` without a time zone, so a database that does
    // not run in UTC shifts it by hours. Days apart keeps the releases in order.
    let older = harness.insert_release("1.0.0", base).await;
    let newer = harness
        .insert_release("2.0.0", base + chrono::Duration::days(2))
        .await;
    let (_, created): (_, SuccessResponse) = harness
        .post_event(&make_release_event("latest-release", Some(older)))
        .await;
    let issue_id = created.take_properties().issue_id();
    assert_eq!(
        harness.issue_status_and_latest_release(issue_id).await,
        ("active".to_string(), Some(older))
    );

    let cases = [
        ("new_release", Some(older), "resolved", Some(older)),
        ("next_occurrence", Some(older), "active", Some(older)),
        ("new_release", None, "active", Some(older)),
        ("new_release", Some(newer), "active", Some(newer)),
        ("new_release", Some(newer), "resolved", Some(newer)),
    ];
    for (resolved_until, release, expected_status, expected_latest) in cases {
        harness.resolve(issue_id, resolved_until).await;

        let (status, body): (_, SuccessResponse) = harness
            .post_event(&make_release_event("latest-release", release))
            .await;

        assert!(status.is_success());
        assert_eq!(body.take_properties().issue_id(), issue_id);
        assert_eq!(
            harness.issue_status_and_latest_release(issue_id).await,
            (expected_status.to_string(), expected_latest),
            "{resolved_until} {release:?}"
        );
    }
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn each_release_in_a_batch_is_applied_to_the_issue(db: PgPool) {
    let harness = TestHarness::new(db);
    let base: DateTime<Utc> = "2026-03-01T12:00:00Z".parse().unwrap();
    let older = harness.insert_release("1.0.0", base).await;
    let newer = harness
        .insert_release("2.0.0", base + chrono::Duration::days(2))
        .await;
    let newest = harness
        .insert_release("3.0.0", base + chrono::Duration::days(4))
        .await;
    let (_, created): (_, SuccessResponse) = harness
        .post_event(&make_release_event("same-batch", Some(older)))
        .await;
    let issue_id = created.take_properties().issue_id();
    harness.resolve(issue_id, "new_release").await;

    let mut events = vec![
        make_release_event("same-batch", Some(older)),
        make_release_event("same-batch", Some(newer)),
        make_release_event("same-batch", Some(newest)),
    ];
    events.extend((0..200).map(|_| make_release_event("same-batch", Some(older))));
    let (status, body): (_, SuccessResponse) = harness.post_events(events).await;

    assert!(status.is_success());
    assert_eq!(body.0.len(), 203);
    for event in &body.0 {
        let properties: ProcessedExceptionProperties =
            serde_json::from_value(event.as_ref().unwrap().properties.clone()).unwrap();
        assert_eq!(properties.issue_id(), issue_id);
    }
    assert_eq!(
        harness.issue_status_and_latest_release(issue_id).await,
        ("active".to_string(), Some(newest))
    );
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn item_results_report_why_an_event_was_suppressed(db: PgPool) {
    let harness = TestHarness::new(db);
    let input = make_event(vec![make_exception("SuppressedError", "will suppress")]);

    let (_, created): (_, SuccessResponse) = harness.post_event(&input).await;
    harness
        .suppress_issue(created.take_properties().issue_id())
        .await;

    let (status, body) = harness.post_body(true, json!([input]), |_| {}).await;

    assert!(status.is_success());
    assert_eq!(
        body,
        json!({ "results": [{ "result": "drop", "reason": "suppressed" }] })
    );
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn malformed_event_fails_alone_only_for_a_caller_that_takes_item_results(db: PgPool) {
    let harness = TestHarness::new(db);
    let valid = make_event(vec![make_exception("Error", "boom")]);
    let body = json!([{ "uuid": "not-an-event" }, valid]);

    let (status, _) = harness.post_body(false, body.clone(), |_| {}).await;
    assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);

    let mut nested = make_event(vec![make_exception("Error", "boom")]);
    nested.properties["nested"] = (0..200).fold(json!(1), |value, _| json!([value]));

    for body in [body, json!([nested, valid])] {
        let (status, response) = harness.post_body(true, body, |_| {}).await;

        assert!(status.is_success(), "Expected success, got {status:?}");
        let results = response["results"].as_array().unwrap();
        assert_eq!(results.len(), 2);
        assert_eq!(results[0]["result"], json!("fail"));
        assert_eq!(results[0]["error"]["code"], json!("invalid_input"));
        assert_eq!(results[1]["result"], json!("ok"));
        assert_eq!(results[1]["value"]["uuid"], json!(valid.uuid));
    }
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn item_results_reject_a_request_with_more_events_than_the_limit(db: PgPool) {
    let harness = TestHarness::new(db);

    let (status, _) = harness
        .post_body(true, json!([0, 0]), |config| {
            config.process_max_events_per_request = 1
        })
        .await;

    assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE);

    let (status, response) = harness.post_body(true, json!("echoed body"), |_| {}).await;
    assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);
    assert!(!response.to_string().contains("echoed body"));
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn item_results_carry_processing_errors_as_an_ingestion_warning(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut input = make_event(vec![]);
    input.properties["$cymbal_errors"] = json!(["sent by the caller"]);

    let (status, response) = harness.post_body(true, json!([input]), |_| {}).await;

    assert!(status.is_success(), "Expected success, got {status:?}");
    let result = &response["results"][0];
    let errors = &result["value"]["properties"]["$cymbal_errors"];
    assert!(
        errors.as_array().is_some_and(
            |errors| !errors.is_empty() && !errors.contains(&json!("sent by the caller"))
        )
    );
    assert_eq!(
        result["warnings"],
        json!([{
            "type": "error_tracking_exception_processing_errors",
            "details": { "eventUuid": input.uuid, "errors": errors },
            "key": input.uuid,
        }])
    );
}

fn use_resolution_stub(addr: std::net::SocketAddr) -> impl FnOnce(&mut ProcessingConfig) {
    move |config| {
        config.remote_resolution_host = "127.0.0.1".to_string();
        config.remote_resolution_port = addr.port();
        config.resolver.internal_api_secret = "test-secret".to_string();
        config.remote_resolution_max_retries = 3;
        config.remote_resolution_retry_backoff_ms = 25;
        config.remote_resolution_retry_max_backoff_ms = 100;
        config.remote_resolution_subscribe_tick_hint_ms = 25;
        config.remote_resolution_dns_refresh_secs = 3600;
    }
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn poison_event_fails_alone_only_for_a_caller_that_takes_item_results(db: PgPool) {
    assert_one_event_ends_alone(db, ErrorKind::Poison, "fail", "invalid_input").await;
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn unresolved_event_asks_for_a_retry_only_for_a_caller_that_takes_item_results(db: PgPool) {
    assert_one_event_ends_alone(db, ErrorKind::Overloaded, "retry", "resolution_unavailable").await;
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn item_results_fail_the_whole_request_when_no_event_resolved(db: PgPool) {
    let harness = TestHarness::new(db);
    let events = vec![
        load_static_event("javascript_chunk_id"),
        load_static_event("javascript_chunk_id_2"),
    ];
    let (addr, _) = common::spawn_stub_server(common::ServerBehavior::ErrorThenError {
        first: ErrorKind::Poison,
        rest: ErrorKind::Overloaded,
    })
    .await;

    let (status, _) = harness
        .post_body(true, json!(events), use_resolution_stub(addr))
        .await;

    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
}

async fn assert_one_event_ends_alone(db: PgPool, kind: ErrorKind, result: &str, code: &str) {
    let harness = TestHarness::new(db);
    let events = vec![
        load_static_event("javascript_chunk_id"),
        load_static_event("javascript_chunk_id_2"),
    ];
    let uuids = events.iter().map(|event| event.uuid).collect::<Vec<_>>();
    let error_after_first = || common::ServerBehavior::ErrorAfterFirst { kind };

    // A caller without item results retries the whole batch, so no issue may exist after the 500.
    let (addr, _) = common::spawn_stub_server(error_after_first()).await;
    let (status, _) = harness
        .post_body(false, json!(events), use_resolution_stub(addr))
        .await;
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
    let (issues,): (i64,) = sqlx::query_as("SELECT count(*) FROM posthog_errortrackingissue")
        .fetch_one(&harness.db)
        .await
        .unwrap();
    assert_eq!(issues, 0);

    let (addr, _) = common::spawn_stub_server(error_after_first()).await;
    let (status, body) = harness
        .post_body(true, json!(events), use_resolution_stub(addr))
        .await;

    assert!(status.is_success(), "Expected success, got {status:?}");
    // The two items reach the stub in either order, so only the split is fixed.
    let mut results = Vec::new();
    for (slot, uuid) in body["results"].as_array().unwrap().iter().zip(&uuids) {
        match slot["result"].as_str() {
            Some("ok") => assert_eq!(slot["value"]["uuid"], json!(uuid)),
            Some(other) if other == result => assert_eq!(slot["error"]["code"], json!(code)),
            other => panic!("unexpected result {other:?}: {slot}"),
        }
        results.push(slot["result"].as_str().unwrap().to_string());
    }
    results.sort();
    let mut expected = vec!["ok", result];
    expected.sort();
    assert_eq!(results, expected);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn item_results_fail_the_whole_request_with_a_503_when_postgres_is_unreachable(db: PgPool) {
    let (addr, _) = common::spawn_stub_server(common::ServerBehavior::Happy).await;
    let mut config = ProcessingConfig::init_with_defaults().unwrap();
    use_resolution_stub(addr)(&mut config);
    let app_ctx = AppContext::new(&config, db.clone(), Arc::new(MockRedisClient::new()))
        .await
        .unwrap();
    let router = get_router(Arc::new(app_ctx));
    let event = make_event(vec![make_exception("Error", "boom")]);

    db.close().await;

    let response = router
        .oneshot(
            Request::builder()
                .method("POST")
                .header("content-type", "application/json")
                .uri("/process")
                .header(ITEM_RESULTS_HEADER, ITEM_RESULTS_VERSION)
                .body(Body::from(serde_json::to_vec(&vec![&event]).unwrap()))
                .unwrap(),
        )
        .await
        .unwrap();

    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn extracts_metadata_from_exceptions(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut exception = make_exception_with_stack(
        "TypeError",
        "Cannot read property 'foo' of undefined",
        vec![
            frame_at(
                make_frame_ts("handleClick"),
                "src/components/Button.tsx",
                42,
                10,
            ),
            frame_at(make_frame_ts("onClick"), "src/App.tsx", 100, 5),
        ],
    );
    exception.mechanism = Some(Mechanism {
        handled: Some(true),
        mechanism_type: None,
        source: None,
        synthetic: None,
        exception_id: None,
        parent_id: None,
    });
    let input = make_event_with_options(vec![exception], None, Some(true));

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;

    assert!(status.is_success());
    let event = body.take_properties();

    assert_eq!(event.types(), ["TypeError"]);
    assert_eq!(event.values(), ["Cannot read property 'foo' of undefined"]);
    assert!(event.is_handled());
    assert!(event
        .sources()
        .iter()
        .any(|source| source == "src/components/Button.tsx"));
    assert!(event.sources().iter().any(|source| source == "src/App.tsx"));
    assert!(event
        .functions()
        .iter()
        .any(|function| function == "handleClick"));
    assert!(event
        .functions()
        .iter()
        .any(|function| function == "onClick"));
}

// Frame resolution tests

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn resolves_javascript_raw_frames(db: PgPool) {
    let harness = TestHarness::new(db);
    let event = load_static_event("javascript");

    let (status, body): (_, SuccessResponse) = harness.post_event(&event).await;

    assert!(status.is_success());
    let exception_list = extract_exception_list(&body);
    assert_json_snapshot!(exception_list.0, {
        "[].id" => "REDACTED",
    });
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn resolves_python_raw_frames(db: PgPool) {
    let harness = TestHarness::new(db);
    let event = load_static_event("python");

    let (status, body): (_, SuccessResponse) = harness.post_event(&event).await;

    assert!(status.is_success());
    let exception_list = extract_exception_list(&body);
    assert_json_snapshot!(exception_list.0, {
        "[].id" => "REDACTED",
    });
}

fn python_event_with_code_variables() -> AnyEvent {
    let mut event = load_static_event("python");
    for frame in event.properties["$exception_list"][0]["stacktrace"]["frames"]
        .as_array_mut()
        .unwrap()
    {
        frame["code_variables"] = json!({"token": "fake-token-for-tests"});
    }
    event
}

fn frames_with_code_variables(body: &SuccessResponse) -> usize {
    let event = body
        .first_event()
        .as_ref()
        .expect("event should be returned");
    event.properties["$exception_list"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|exception| exception["stacktrace"]["frames"].as_array())
        .flatten()
        .filter(|frame| !frame["code_variables"].is_null())
        .count()
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn drops_code_variables_replayed_from_stored_frames(db: PgPool) {
    let harness = TestHarness::new(db);

    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&python_event_with_code_variables(), |_| {})
        .await;
    assert!(status.is_success());
    assert!(frames_with_code_variables(&body) > 0);

    // The second event carries no code variables, so any that come back are replayed records.
    let mut event = load_static_event("python");
    event.uuid = Uuid::now_v7();
    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&event, |config| {
            config.drop_code_variables_team_ids = "1".to_string();
        })
        .await;
    assert!(status.is_success());
    assert_eq!(frames_with_code_variables(&body), 0);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn does_not_store_code_variables_for_listed_teams(db: PgPool) {
    let harness = TestHarness::new(db.clone());

    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&python_event_with_code_variables(), |config| {
            config.drop_code_variables_team_ids = "1".to_string();
        })
        .await;

    assert!(status.is_success());
    assert_eq!(frames_with_code_variables(&body), 0);
    let (stored, stored_with_code_variables): (i64, i64) = sqlx::query_as(
        "SELECT count(*), count(*) FILTER (WHERE contents ? 'code_variables')
         FROM posthog_errortrackingstackframe WHERE team_id = 1",
    )
    .fetch_one(&db)
    .await
    .unwrap();
    assert!(stored > 0);
    assert_eq!(stored_with_code_variables, 0);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn drops_code_variables_from_events_that_fail_to_parse(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut event = python_event_with_code_variables();
    // A python frame without `function` does not deserialize, so the event is returned as sent.
    event.properties["$exception_list"][0]["stacktrace"]["frames"][0]
        .as_object_mut()
        .unwrap()
        .remove("function");

    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&event, |config| {
            config.drop_code_variables_team_ids = "1".to_string();
        })
        .await;

    assert!(status.is_success());
    let returned = body
        .first_event()
        .as_ref()
        .expect("event should be returned");
    assert!(returned.properties["$cymbal_errors"].is_array());
    assert_eq!(frames_with_code_variables(&body), 0);
}

const FAKE_DB_PASSWORD: &str = "fake-pass-for-tests";

fn python_event_with_database_url() -> AnyEvent {
    let mut event = load_static_event("python");
    for frame in event.properties["$exception_list"][0]["stacktrace"]["frames"]
        .as_array_mut()
        .unwrap()
    {
        frame["code_variables"] =
            json!({"url": format!("postgresql://app:{FAKE_DB_PASSWORD}@db.example.com/app")});
    }
    event
}

fn exception_list_contains(body: &SuccessResponse, needle: &str) -> bool {
    let event = body
        .first_event()
        .as_ref()
        .expect("event should be returned");
    event.properties["$exception_list"]
        .to_string()
        .contains(needle)
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn stores_masked_code_variables(db: PgPool) {
    let harness = TestHarness::new(db.clone());

    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&python_event_with_database_url(), |_| {})
        .await;

    assert!(status.is_success());
    assert!(!exception_list_contains(&body, FAKE_DB_PASSWORD));
    let (stored, stored_unmasked): (i64, i64) = sqlx::query_as(
        "SELECT count(*), count(*) FILTER (WHERE contents::text LIKE '%' || $1 || '%')
         FROM posthog_errortrackingstackframe WHERE team_id = 1",
    )
    .bind(FAKE_DB_PASSWORD)
    .fetch_one(&db)
    .await
    .unwrap();
    assert!(stored > 0);
    assert_eq!(stored_unmasked, 0);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn masks_code_variables_replayed_from_stored_frames(db: PgPool) {
    let harness = TestHarness::new(db.clone());

    let (status, _): (_, SuccessResponse) = harness
        .post_event_with_config(&python_event_with_database_url(), |_| {})
        .await;
    assert!(status.is_success());
    // Stands in for frame records stored before masking existed.
    let unmasked =
        json!({"url": format!("postgresql://app:{FAKE_DB_PASSWORD}@db.example.com/app")});
    let rewritten = sqlx::query(
        "UPDATE posthog_errortrackingstackframe
         SET contents = jsonb_set(contents, '{code_variables}', $1)
         WHERE team_id = 1 AND contents ? 'code_variables'",
    )
    .bind(unmasked)
    .execute(&db)
    .await
    .unwrap()
    .rows_affected();
    assert!(rewritten > 0);

    // The second event carries no code variables, so any that come back are replayed records.
    let mut event = load_static_event("python");
    event.uuid = Uuid::now_v7();
    let (status, body): (_, SuccessResponse) = harness.post_event_with_config(&event, |_| {}).await;
    assert!(status.is_success());
    assert!(!exception_list_contains(&body, FAKE_DB_PASSWORD));
    assert!(exception_list_contains(&body, REDACTED));
}

fn php_event_with_code_variables() -> AnyEvent {
    let mut event = load_static_event("python");
    event.properties["$exception_list"][0]["stacktrace"]["frames"] = json!([{
        "platform": "php",
        "filename": "Checkout.php",
        "function": "Checkout::pay",
        "lineno": 42,
        "in_app": true,
        "code_variables": {
            "$orderId": 1,
            "$url": format!("postgresql://app:{FAKE_DB_PASSWORD}@db.example.com/app"),
        },
    }]);
    event
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn returns_masked_php_code_variables(db: PgPool) {
    let harness = TestHarness::new(db);

    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&php_event_with_code_variables(), |_| {})
        .await;

    assert!(status.is_success());
    let event = body
        .first_event()
        .as_ref()
        .expect("event should be returned");
    let variables =
        &event.properties["$exception_list"][0]["stacktrace"]["frames"][0]["code_variables"];
    assert_eq!(variables["$orderId"], json!(1));
    assert!(variables["$url"].as_str().unwrap().contains(REDACTED));
    assert!(!exception_list_contains(&body, FAKE_DB_PASSWORD));
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn drops_php_code_variables_for_listed_teams(db: PgPool) {
    let harness = TestHarness::new(db);

    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_config(&php_event_with_code_variables(), |config| {
            config.drop_code_variables_team_ids = "1".to_string();
        })
        .await;

    assert!(status.is_success());
    assert_eq!(frames_with_code_variables(&body), 0);
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn resolves_javascript_with_sourcemaps(db: PgPool) {
    let harness = TestHarness::new(db.clone());
    let event = load_static_event("javascript_chunk_id");

    // Set up symbol set record in database
    insert_symbol_set_record(&db, 1, "1234").await;

    // Set up S3 mock to return sourcemap
    let mut s3_client = MockS3Client::new();
    s3_client
        .expect_ping_bucket()
        .with(predicate::eq(STORAGE_BUCKET.to_string()))
        .returning(|_| Ok(()));
    s3_client
        .expect_get()
        .with(
            predicate::eq(STORAGE_BUCKET.to_string()),
            predicate::eq("1234"),
        )
        .returning(|_, chunk_id| get_sourcemap(chunk_id));

    let (status, body): (_, SuccessResponse) = harness
        .post_event_with_s3(&event, Arc::new(s3_client))
        .await;

    assert!(status.is_success());
    let exception_list = extract_exception_list(&body);
    assert_json_snapshot!(exception_list.0, {
        "[].id" => "REDACTED",
    });
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn handles_missing_sourcemap(db: PgPool) {
    let harness = TestHarness::new(db);
    let event = load_static_event("javascript_chunk_id_2");

    // No sourcemap record in database, so resolution will fail gracefully
    let (status, body): (_, SuccessResponse) = harness.post_event(&event).await;

    assert!(status.is_success());
    let exception_list = extract_exception_list(&body);
    assert_json_snapshot!(exception_list.0, {
        "[].id" => "REDACTED",
    });
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn remote_resolution_http_process_streams_same_team_events_as_items(db: PgPool) {
    // Per-team routing collapses all of a team's exceptions onto one routing
    // key, but the final gRPC contract sends them as independent streamed
    // ResolveItems. The HTTP response shape must still preserve input order
    // and length.
    let harness = TestHarness::new(db);
    let (addr, _streams, items) =
        common::spawn_recording_stub_server(common::ServerBehavior::Happy).await;
    let first = load_static_event("javascript_chunk_id");
    let second = load_static_event("javascript_chunk_id_2");
    let expected_uuids = [first.uuid, second.uuid];

    let (status, body): (_, SuccessResponse) = harness
        .post_events_with_remote_resolution(vec![first, second], addr)
        .await;

    assert!(status.is_success(), "Expected success, got {status:?}");
    assert_eq!(body.0.len(), 2, "HTTP response length must match request");
    assert_eq!(
        body.0[0].as_ref().map(|event| event.uuid),
        Some(expected_uuids[0])
    );
    assert_eq!(
        body.0[1].as_ref().map(|event| event.uuid),
        Some(expected_uuids[1])
    );

    let recorded = items.lock().unwrap();
    assert_eq!(
        recorded.len(),
        2,
        "the stream must carry one item per submitted exception",
    );

    let mut payloads = recorded
        .iter()
        .map(|item| String::from_utf8(item.exception_json.clone()).expect("exception JSON is utf8"))
        .collect::<Vec<_>>();
    payloads.sort();
    assert!(payloads
        .iter()
        .any(|payload| payload.contains("\"chunk_id\":\"1234\"")));
    assert!(payloads
        .iter()
        .any(|payload| payload.contains("\"chunk_id\":\"124\"")));
}

// ---- Versioned fingerprinting: used-fingerprint semantics ----

fn resolved_stack_event(source: &str) -> AnyEvent {
    make_event(vec![make_exception_with_stack(
        "Error",
        "boom",
        vec![frame_at(make_frame_js("handleClick"), source, 42, 10)],
    )])
}

fn automatic_fingerprint(version: FingerprintVersion, event: &AnyEvent) -> Fingerprint {
    let props: ProcessedExceptionProperties = serde_json::from_value(event.properties.clone())
        .expect("event properties should deserialize");
    version.compute(props.exception_list())
}

fn grouping_rule_bytecode() -> JsonValue {
    // return properties.test_value = 'test_value'
    json!([
        "_H",
        1,
        32,
        "test_value",
        32,
        "test_value",
        32,
        "properties",
        1,
        2,
        11,
        38
    ])
}

async fn insert_grouping_rule(db: &PgPool) -> Uuid {
    let id = Uuid::now_v7();
    let bytecode = grouping_rule_bytecode();
    sqlx::query(
        r#"
            INSERT INTO posthog_errortrackinggroupingrule
                (id, team_id, order_key, bytecode, created_at, updated_at)
            VALUES ($1, 1, 0, $2, NOW(), NOW())
        "#,
    )
    .bind(id)
    .bind(&bytecode)
    .execute(db)
    .await
    .unwrap();
    id
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn new_issue_uses_newest_fingerprint_version(db: PgPool) {
    let harness = TestHarness::new(db);
    let input = resolved_stack_event("src/app.js");

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());

    let event = body.first_event().as_ref().unwrap();
    let v2 = automatic_fingerprint(FingerprintVersion::V2, event);

    assert!(event.properties.get("$exception_fingerprints").is_none());
    assert!(event
        .properties
        .get("$exception_proposed_fingerprint")
        .is_none());
    assert_eq!(
        event.properties["$exception_fingerprint_version"],
        json!("v2")
    );
    assert_eq!(event.properties["$exception_fingerprint"], json!(v2.value));
    assert_eq!(
        event.properties["$exception_fingerprint_record"],
        json!(v2.record)
    );
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn new_issue_stores_event_timestamp_as_fingerprint_first_seen(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut input = resolved_stack_event("src/app.js");
    input.timestamp = "2020-02-03T04:05:06.789Z".to_string();

    let (status, body): (_, SuccessResponse) = harness.post_event(&input).await;
    assert!(status.is_success());

    let event = body.first_event().as_ref().unwrap();
    let fingerprint = event.properties["$exception_fingerprint"]
        .as_str()
        .expect("fingerprint should be a string");
    let stored_first_seen: Option<DateTime<Utc>> = sqlx::query_scalar(
        "SELECT first_seen FROM posthog_errortrackingissuefingerprintv2 WHERE team_id = 1 AND fingerprint = $1",
    )
    .bind(fingerprint)
    .fetch_one(&harness.db)
    .await
    .expect("first_seen should be queryable");

    assert_eq!(
        stored_first_seen,
        Some(input.timestamp.parse().expect("timestamp should be valid"))
    );
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn existing_issue_under_older_version_wins(db: PgPool) {
    let harness = TestHarness::new(db);
    let input = resolved_stack_event("src/app.js");

    let (_, body): (_, SuccessResponse) = harness.post_event(&input).await;
    let event = body.first_event().as_ref().unwrap();
    let v1_value = automatic_fingerprint(FingerprintVersion::V1, event).value;
    let v2_value = event.properties["$exception_fingerprint"]
        .as_str()
        .expect("fingerprint should be a string")
        .to_string();
    let issue_id = harness.get_issue_id().await;

    // Simulate a pre-existing issue created by the old algorithm.
    sqlx::query("UPDATE posthog_errortrackingissuefingerprintv2 SET fingerprint = $1 WHERE fingerprint = $2")
        .bind(&v1_value)
        .bind(&v2_value)
        .execute(&harness.db)
        .await
        .expect("Should repoint fingerprint row");

    let (_, body): (_, SuccessResponse) = harness.post_event(&input).await;
    let event = body.first_event().as_ref().unwrap();

    assert_eq!(event.properties["$exception_fingerprint"], json!(v1_value));
    assert_eq!(
        event.properties["$exception_fingerprint_version"],
        json!("v1")
    );
    assert_eq!(event.properties["$exception_issue_id"], json!(issue_id));
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn legacy_order_issue_wins_via_legacy_version(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut input = make_event(vec![make_exception_with_stack(
        "Error",
        "boom",
        vec![
            frame_at(make_frame_js("main"), "src/app.js", 10, 1),
            frame_at(make_frame_js("crash"), "src/app.js", 42, 10),
        ],
    )]);
    // A crash-first SDK below any cutoff: wire-order normalization reverses
    // the frames at ingest.
    input.properties["$lib"] = json!("posthog-go");
    input.properties["$lib_version"] = json!("1.0.0");

    let (_, body): (_, SuccessResponse) = harness.post_event(&input).await;
    let event = body.first_event().as_ref().unwrap();
    let canonical_value = event.properties["$exception_fingerprint"]
        .as_str()
        .expect("fingerprint should be a string")
        .to_string();
    let issue_id = harness.get_issue_id().await;

    // The fingerprint the same event produced before wire-order normalization
    // deployed: the newest version, computed over the legacy (crash-first)
    // frame order.
    let mut legacy_list = extract_exception_list(&body);
    for exc in legacy_list.iter_mut() {
        if let Some(Stacktrace::Resolved { frames }) = &mut exc.stack {
            frames.reverse();
        }
    }
    let legacy_value = FingerprintVersion::V2.compute(&legacy_list).value;
    assert_ne!(legacy_value, canonical_value);

    // Simulate the issue having been created pre-normalization: its only
    // fingerprint row carries the legacy-order value.
    sqlx::query("UPDATE posthog_errortrackingissuefingerprintv2 SET fingerprint = $1 WHERE fingerprint = $2")
        .bind(&legacy_value)
        .bind(&canonical_value)
        .execute(&harness.db)
        .await
        .expect("Should repoint fingerprint row");

    let (_, body): (_, SuccessResponse) = harness.post_event(&input).await;
    let event = body.first_event().as_ref().unwrap();

    // Version selection finds the pre-flip issue through the V2Legacy hash:
    // the event carries the legacy fingerprint and version, links to the same
    // issue, and no canonical row is written — the issue stays keyed on its
    // pre-flip fingerprint until it ages out (or a later decision aliases it).
    assert_eq!(
        event.properties["$exception_fingerprint"],
        json!(legacy_value)
    );
    assert_eq!(
        event.properties["$exception_fingerprint_version"],
        json!("v2_legacy")
    );
    assert_eq!(event.properties["$exception_issue_id"], json!(issue_id));

    let canonical_rows: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM posthog_errortrackingissuefingerprintv2 WHERE fingerprint = $1",
    )
    .bind(&canonical_value)
    .fetch_one(&harness.db)
    .await
    .expect("count should work");
    assert_eq!(canonical_rows, 0, "no alias row is written");
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn newer_version_merges_events_the_old_algorithm_splits(db: PgPool) {
    let harness = TestHarness::new(db);
    // Same crash, cache-busted source URLs: v1 splits on the query string, v2 strips it.
    let input_a = resolved_stack_event("src/app.js?v=abc123");
    let input_b = resolved_stack_event("src/app.js?v=def456");

    let (_, body_a): (_, SuccessResponse) = harness.post_event(&input_a).await;
    let (_, body_b): (_, SuccessResponse) = harness.post_event(&input_b).await;
    let event_a = body_a.first_event().as_ref().unwrap();
    let event_b = body_b.first_event().as_ref().unwrap();

    assert_ne!(
        automatic_fingerprint(FingerprintVersion::V1, event_a).value,
        automatic_fingerprint(FingerprintVersion::V1, event_b).value
    );
    assert_eq!(
        event_a.properties["$exception_fingerprint_version"],
        json!("v2")
    );
    assert_eq!(
        event_b.properties["$exception_fingerprint_version"],
        json!("v2")
    );

    // One issue for both events, keyed by the shared newest-version fingerprint.
    assert_eq!(
        event_a.properties["$exception_issue_id"],
        event_b.properties["$exception_issue_id"]
    );
    assert_eq!(
        event_a.properties["$exception_fingerprint"],
        event_b.properties["$exception_fingerprint"]
    );
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn manual_fingerprint_keeps_custom_value(db: PgPool) {
    let harness = TestHarness::new(db);
    let mut input = make_event_with_options(
        vec![make_exception("TypeError", "cannot read property")],
        Some("custom-fingerprint"),
        None,
    );
    input.properties["$exception_fingerprint_version"] = json!("v1");

    let (_, body): (_, SuccessResponse) = harness.post_event(&input).await;
    let event = body.first_event().as_ref().unwrap();

    assert_eq!(
        event.properties["$exception_fingerprint"],
        "custom-fingerprint"
    );
    assert_eq!(
        event.properties["$exception_fingerprint_record"],
        serde_json::json!([{ "type": "manual" }])
    );

    assert!(event.properties.get("$exception_fingerprints").is_none());
    assert!(event
        .properties
        .get("$exception_proposed_fingerprint")
        .is_none());
    assert!(event
        .properties
        .get("$exception_fingerprint_version")
        .is_none());
}

#[sqlx::test(migrations = "./tests/test_migrations")]
async fn grouping_rule_sets_custom_fingerprint_without_proposed_fingerprint(db: PgPool) {
    let harness = TestHarness::new(db.clone());
    let rule_id = insert_grouping_rule(&db).await;
    let mut input = make_event(vec![make_exception("TypeError", "cannot read property")]);
    input.properties["test_value"] = json!("test_value");
    input.properties["$exception_fingerprint_version"] = json!("v1");

    let (_, body): (_, SuccessResponse) = harness.post_event(&input).await;
    let event = body.first_event().as_ref().unwrap();

    assert_eq!(
        event.properties["$exception_fingerprint"],
        json!(format!("custom-rule:{rule_id}"))
    );
    assert!(event
        .properties
        .get("$exception_proposed_fingerprint")
        .is_none());
    assert!(event
        .properties
        .get("$exception_fingerprint_version")
        .is_none());
    assert_eq!(
        event.properties["$exception_fingerprint_record"],
        json!([{ "type": "custom", "rule_id": rule_id }])
    );
}
