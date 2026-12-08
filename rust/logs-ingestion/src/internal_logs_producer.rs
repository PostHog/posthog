//! `internal-logs-producer.ts`: posts internal logs, such as hog function logs, to capture-logs as signed OTLP batches.
//!
//! Delivery runs in the background, so a slow or down capture-logs never slows the caller. A record is lost only when
//! the buffer is full, its retries time out, capture-logs rejects it, or `drain` times out.

use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use metrics::{counter, gauge};
use rand::Rng;
use tokio::time::Instant;

use crate::internal_logs::{
    internal_source_service_name, sign_internal_logs, TeamMatcher, INTERNAL_LOGS_HTTP_HEADER,
    INTERNAL_SOURCE_SERVICE_NAMES,
};
use crate::js::{json_stringify, utf16_prefix_lossy, JsObject, JsValue};
use crate::metric_rules::OtlpTransport;
use crate::pipeline::TeamManager;
use crate::rate_limiter::Clock;

pub const RECORDS_COUNTER: &str = "logs_internal_producer_records_total";
const BUFFERED_BYTES_GAUGE: &str = "logs_internal_producer_buffered_bytes";
const IN_FLIGHT_GAUGE: &str = "logs_internal_producer_in_flight_requests";

/// Half of capture-logs' default 2 MiB body limit, which leaves room for the envelope.
const MAX_REQUEST_RECORD_BYTES: usize = 1024 * 1024;
/// A JSON-escaped character takes at most 6 bytes, so a message cut to this many UTF-16 units always fits in one request.
const MAX_MESSAGE_LENGTH: usize = 128 * 1024;
/// The librdkafka default `request.timeout.ms`, and above the time capture-logs waits for its own Kafka write.
pub const ATTEMPT_TIMEOUT: Duration = Duration::from_secs(30);
const RETRY_BASE_DELAY_MS: f64 = 100.0;
const RETRY_MAX_DELAY_MS: f64 = 5_000.0;
const DRAIN_POLL: Duration = Duration::from_millis(50);

#[derive(Debug, Clone, PartialEq)]
pub struct InternalLogsProducerConfig {
    /// MUST be the in-cluster capture-logs service: the signature makes the logs unbilled.
    pub url: String,
    pub signing_keys: String,
    pub teams: String,
    pub max_in_flight: usize,
    pub max_buffered_bytes: usize,
    pub retry_timeout: Duration,
}

impl Default for InternalLogsProducerConfig {
    fn default() -> Self {
        Self {
            url: String::new(),
            signing_keys: String::new(),
            teams: String::new(),
            max_in_flight: 20,
            max_buffered_bytes: 64 * 1024 * 1024,
            retry_timeout: Duration::from_millis(300_000),
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct InternalLogEntry {
    pub team_id: i64,
    pub log_source_id: String,
    pub instance_id: String,
    pub timestamp_ms: f64,
    pub level: &'static str,
    pub message: String,
}

fn count_records(source: &'static str, outcome: &'static str, records: usize) {
    if records > 0 {
        counter!(RECORDS_COUNTER, "source" => source, "outcome" => outcome)
            .increment(records as u64);
    }
}

fn severity_number(level: &str) -> f64 {
    match level {
        "debug" => 5.0,
        "info" => 9.0,
        "warn" => 13.0,
        "error" => 17.0,
        _ => 0.0,
    }
}

fn string_value(value: &str) -> JsValue {
    let mut o = JsObject::new();
    o.insert_str("stringValue", JsValue::string(value));
    JsValue::Object(o)
}

fn key_value(key: &str, value: &str) -> JsValue {
    let mut o = JsObject::new();
    o.insert_str("key", JsValue::string(key));
    o.insert_str("value", string_value(value));
    JsValue::Object(o)
}

pub fn to_otlp_log_record(entry: &InternalLogEntry) -> String {
    let mut o = JsObject::new();
    let nanos = entry.timestamp_ms.trunc() as i128 * 1_000_000;
    o.insert_str("timeUnixNano", JsValue::string(&nanos.to_string()));
    o.insert_str("severityText", JsValue::string(&entry.level.to_uppercase()));
    o.insert_str(
        "severityNumber",
        JsValue::Number(severity_number(entry.level)),
    );
    // capture-logs rejects a request with an unpaired surrogate, so a cut inside a pair writes U+FFFD.
    let message = utf16_prefix_lossy(&entry.message, MAX_MESSAGE_LENGTH);
    o.insert_str(
        "body",
        string_value(message.as_deref().unwrap_or(&entry.message)),
    );
    o.insert_str(
        "attributes",
        JsValue::Array(vec![
            key_value("log_source_id", &entry.log_source_id),
            key_value("instance_id", &entry.instance_id),
        ]),
    );
    json_stringify(&JsValue::Object(o))
}

fn to_otlp_body(source: &str, service_name: &str, records: &[String]) -> String {
    let mut resource = JsObject::new();
    resource.insert_str(
        "attributes",
        JsValue::Array(vec![key_value("service.name", service_name)]),
    );
    let mut scope = JsObject::new();
    scope.insert_str("name", JsValue::string(source));
    format!(
        r#"{{"resourceLogs":[{{"resource":{},"scopeLogs":[{{"scope":{},"logRecords":[{}]}}]}}]}}"#,
        json_stringify(&JsValue::Object(resource)),
        json_stringify(&JsValue::Object(scope)),
        records.join(",")
    )
}

type BatchKey = (&'static str, i64);

struct Request {
    source: &'static str,
    team_id: i64,
    records: Vec<String>,
    bytes: usize,
}

/// Removes up to `MAX_REQUEST_RECORD_BYTES` of records from the front of the batch, and at least one.
fn take_request((source, team_id): BatchKey, batch: &mut VecDeque<String>) -> Request {
    let mut records = Vec::new();
    let mut bytes = 0;
    while let Some(record) = batch.front() {
        if !records.is_empty() && bytes + record.len() > MAX_REQUEST_RECORD_BYTES {
            break;
        }
        bytes += record.len();
        records.push(batch.pop_front().expect("front exists"));
    }
    Request {
        source,
        team_id,
        records,
        bytes,
    }
}

#[derive(Default)]
struct State {
    /// One batch per source and team, so records that wait for a request slot leave together.
    waiting: HashMap<BatchKey, VecDeque<String>>,
    /// The keys of `waiting`, in the order they get a request slot.
    waiting_order: VecDeque<BatchKey>,
    /// Waiting and in-flight records, because each holds its bytes until its request settles.
    buffered_bytes: usize,
    /// Source, record count and bytes of each open request.
    in_flight: HashMap<u64, (&'static str, usize, usize)>,
    next_request: u64,
    /// Set when `drain` ends. After it nothing is sent or counted twice, and a retrying request stops.
    stopped: bool,
}

impl State {
    fn is_idle(&self) -> bool {
        self.in_flight.is_empty() && self.waiting.is_empty()
    }

    fn report(&self) {
        gauge!(BUFFERED_BYTES_GAUGE).set(self.buffered_bytes as f64);
        gauge!(IN_FLIGHT_GAUGE).set(self.in_flight.len() as f64);
    }
}

enum Outcome {
    Sent,
    Rejected(u16),
    UnknownTeam,
    Retry(String),
}

struct Shared {
    config: InternalLogsProducerConfig,
    enabled: bool,
    teams: TeamMatcher,
    team_manager: Arc<dyn TeamManager>,
    transport: Arc<dyn OtlpTransport>,
    clock: Clock,
    state: Mutex<State>,
}

#[derive(Clone)]
pub struct InternalLogsProducer {
    shared: Arc<Shared>,
}

impl InternalLogsProducer {
    pub fn new(
        config: InternalLogsProducerConfig,
        team_manager: Arc<dyn TeamManager>,
        transport: Arc<dyn OtlpTransport>,
        clock: Clock,
    ) -> Self {
        let enabled = !config.url.is_empty() && !config.signing_keys.trim().is_empty();
        let teams = TeamMatcher::build(&config.teams);
        Self {
            shared: Arc::new(Shared {
                config,
                enabled,
                teams,
                team_manager,
                transport,
                clock,
                state: Mutex::new(State::default()),
            }),
        }
    }

    /// False when `enqueue` would drop every record of this team, so a caller can skip building them.
    pub fn accepts(&self, team_id: i64) -> bool {
        self.shared.enabled && self.shared.teams.matches(team_id)
    }

    fn known_source(&self, source: &str) -> Option<&'static str> {
        if !self.shared.enabled {
            return None;
        }
        INTERNAL_SOURCE_SERVICE_NAMES
            .iter()
            .find(|(s, _)| *s == source)
            .map(|(s, _)| *s)
    }

    /// Counts the records `enqueue` would send as `loop_guard`, so logs kept out of a loop show on the dashboard.
    pub fn skip_looping(&self, source: &str, team_ids: impl IntoIterator<Item = i64>) {
        let Some(source) = self.known_source(source) else {
            return;
        };
        let n = team_ids
            .into_iter()
            .filter(|t| self.shared.teams.matches(*t))
            .count();
        count_records(source, "loop_guard", n);
    }

    pub fn enqueue(&self, source: &str, entries: impl IntoIterator<Item = InternalLogEntry>) {
        let Some(source) = self.known_source(source) else {
            return;
        };
        let mut dropped = 0;
        let mut abandoned = 0;
        let mut state = self.shared.state.lock().unwrap();
        for entry in entries {
            if !self.shared.teams.matches(entry.team_id) {
                continue;
            }
            if state.stopped {
                abandoned += 1;
                continue;
            }
            let record = to_otlp_log_record(&entry);
            if state.buffered_bytes + record.len() > self.shared.config.max_buffered_bytes {
                dropped += 1;
                continue;
            }
            state.buffered_bytes += record.len();
            let key = (source, entry.team_id);
            match state.waiting.get_mut(&key) {
                Some(batch) => batch.push_back(record),
                None => {
                    state.waiting.insert(key, VecDeque::from([record]));
                    state.waiting_order.push_back(key);
                }
            }
        }
        count_records(source, "dropped", dropped);
        count_records(source, "abandoned", abandoned);
        state.report();
    }

    /// Starts sending the waiting records. Never blocks.
    pub fn flush(&self) {
        pump(&self.shared);
    }

    /// Sends what is left until the timeout, then stops and counts the rest as abandoned. Call on shutdown.
    pub async fn drain(&self, timeout: Duration) {
        let deadline = Instant::now() + timeout;
        pump(&self.shared);
        loop {
            {
                let state = self.shared.state.lock().unwrap();
                if state.stopped || state.is_idle() || Instant::now() >= deadline {
                    break;
                }
            }
            tokio::time::sleep(DRAIN_POLL.min(deadline - Instant::now())).await;
        }
        let mut state = self.shared.state.lock().unwrap();
        if !state.stopped && !state.is_idle() {
            abandon(&mut state);
        }
        state.stopped = true;
    }
}

fn abandon(state: &mut State) {
    state.stopped = true;
    let mut total = 0;
    for ((source, _), batch) in &state.waiting {
        count_records(source, "abandoned", batch.len());
        total += batch.len();
    }
    for (source, records, _) in state.in_flight.values() {
        count_records(source, "abandoned", *records);
        total += records;
    }
    tracing::warn!(
        abandoned_records = total,
        in_flight_requests = state.in_flight.len(),
        "Internal logs producer stopped before all records were sent"
    );
    state.waiting.clear();
    state.waiting_order.clear();
    state.buffered_bytes = state.in_flight.values().map(|(_, _, bytes)| bytes).sum();
    state.report();
}

fn pump(shared: &Arc<Shared>) {
    let mut state = shared.state.lock().unwrap();
    while state.in_flight.len() < shared.config.max_in_flight {
        let Some(key) = state.waiting_order.pop_front() else {
            break;
        };
        let batch = state
            .waiting
            .get_mut(&key)
            .expect("every ordered key waits");
        let request = take_request(key, batch);
        // The rest of the batch goes to the back, so each team gets its turn.
        if batch.is_empty() {
            state.waiting.remove(&key);
        } else {
            state.waiting_order.push_back(key);
        }
        let id = state.next_request;
        state.next_request += 1;
        state
            .in_flight
            .insert(id, (request.source, request.records.len(), request.bytes));
        let task_shared = shared.clone();
        tokio::spawn(async move {
            let bytes = request.bytes;
            deliver(&task_shared, request).await;
            {
                let mut state = task_shared.state.lock().unwrap();
                state.in_flight.remove(&id);
                state.buffered_bytes = state.buffered_bytes.saturating_sub(bytes);
            }
            pump(&task_shared);
        });
    }
    state.report();
}

fn is_stopped(shared: &Shared) -> bool {
    shared.state.lock().unwrap().stopped
}

async fn deliver(shared: &Shared, request: Request) {
    let Request {
        source,
        team_id,
        records,
        ..
    } = request;
    let service_name = internal_source_service_name(source).unwrap_or_default();
    let body = to_otlp_body(source, service_name, &records);
    let deadline = Instant::now() + shared.config.retry_timeout;
    let mut attempt_number = 0i32;
    while !is_stopped(shared) {
        let outcome = attempt(shared, source, team_id, &body, deadline).await;
        if is_stopped(shared) {
            return;
        }
        let detail = match outcome {
            Outcome::Sent => return count_records(source, "sent", records.len()),
            Outcome::UnknownTeam => return count_records(source, "unknown_team", records.len()),
            Outcome::Rejected(status) => {
                tracing::warn!(
                    source,
                    team_id,
                    status,
                    "Internal logs batch rejected by capture-logs"
                );
                return count_records(source, "rejected", records.len());
            }
            Outcome::Retry(detail) => detail,
        };
        let cap = RETRY_MAX_DELAY_MS.min(RETRY_BASE_DELAY_MS * 2f64.powi(attempt_number.min(30)));
        let wait = Duration::from_secs_f64(rand::thread_rng().gen::<f64>() * cap / 1000.0);
        if Instant::now() + wait > deadline {
            count_records(source, "failed", records.len());
            tracing::warn!(
                source,
                team_id,
                attempts = attempt_number + 1,
                last = %detail,
                "Internal logs batch failed after retries"
            );
            return;
        }
        tokio::time::sleep(wait).await;
        attempt_number += 1;
    }
}

async fn attempt(
    shared: &Shared,
    source: &'static str,
    team_id: i64,
    body: &str,
    deadline: Instant,
) -> Outcome {
    // A team lookup has no timeout of its own, so a stalled Postgres would hold this request slot past the deadline.
    let team = match tokio::time::timeout_at(deadline, shared.team_manager.get_team(team_id)).await
    {
        Err(_) => return Outcome::Retry("team lookup timed out".to_string()),
        Ok(Err(error)) => return Outcome::Retry(error.to_string()),
        Ok(Ok(team)) => team,
    };
    if is_stopped(shared) {
        return Outcome::Retry("stopped".to_string());
    }
    let Some(team) = team else {
        return Outcome::UnknownTeam;
    };
    // Signed once per attempt, because a retried signature can fall outside the window and be billed.
    let signature = match sign_internal_logs(
        &shared.config.signing_keys,
        source,
        team_id,
        (shared.clock)(),
    ) {
        Ok(signature) => signature,
        Err(error) => return Outcome::Retry(error.to_string()),
    };
    let headers = [
        ("Content-Type", "application/json".to_string()),
        ("Authorization", format!("Bearer {}", team.api_token)),
        (INTERNAL_LOGS_HTTP_HEADER, signature),
    ];
    let timeout = ATTEMPT_TIMEOUT
        .min(deadline.saturating_duration_since(Instant::now()))
        .max(Duration::from_millis(1));
    match tokio::time::timeout(
        timeout,
        shared.transport.post(&shared.config.url, &headers, body),
    )
    .await
    {
        Err(_) => Outcome::Retry("request timed out".to_string()),
        Ok(Err(error)) => Outcome::Retry(error.to_string()),
        Ok(Ok(status)) if (200..300).contains(&status) => Outcome::Sent,
        // Any other 4xx is a bad request, which fails the same way on every attempt.
        Ok(Ok(status)) if status >= 500 || status == 408 || status == 429 => {
            Outcome::Retry(status.to_string())
        }
        Ok(Ok(status)) => Outcome::Rejected(status),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::internal_logs::default_internal_source_policies;
    use crate::internal_logs::InternalLogsVerifier;
    use crate::pipeline::Team;
    use async_trait::async_trait;

    const KEY: &str = "internal-logs-test-key";
    const URL: &str = "http://capture-logs.test/i/v1/logs";
    const NOW_MS: f64 = 1_793_102_400_000.0;

    struct Teams {
        fail_first: Mutex<u32>,
        hang: bool,
    }

    #[async_trait]
    impl TeamManager for Teams {
        async fn get_team(&self, team_id: i64) -> anyhow::Result<Option<Team>> {
            if self.hang {
                futures::future::pending::<()>().await;
            }
            {
                let mut fail = self.fail_first.lock().unwrap();
                if *fail > 0 {
                    *fail -= 1;
                    anyhow::bail!("connection reset");
                }
            }
            Ok((team_id < 100).then(|| Team {
                id: team_id,
                api_token: format!("phc_team_{team_id}"),
                logs_settings: None,
            }))
        }
        async fn get_team_by_token(&self, _: &str) -> anyhow::Result<Option<Team>> {
            Ok(None)
        }
        async fn set_teams_ingested_data(&self, _: &[i64]) -> anyhow::Result<()> {
            Ok(())
        }
    }

    type Sent = Vec<(Vec<(String, String)>, String)>;

    /// Answers each call with the next status, then 200. A gate holds every answer until it opens.
    struct Transport {
        statuses: Mutex<VecDeque<anyhow::Result<u16>>>,
        sent: Mutex<Sent>,
        gate: tokio::sync::watch::Receiver<bool>,
    }

    #[async_trait]
    impl OtlpTransport for Transport {
        async fn post(
            &self,
            url: &str,
            headers: &[(&str, String)],
            body: &str,
        ) -> anyhow::Result<u16> {
            assert_eq!(url, URL);
            self.sent.lock().unwrap().push((
                headers
                    .iter()
                    .map(|(k, v)| (k.to_string(), v.clone()))
                    .collect(),
                body.to_string(),
            ));
            let mut gate = self.gate.clone();
            let _ = gate.wait_for(|open| *open).await;
            self.statuses.lock().unwrap().pop_front().unwrap_or(Ok(200))
        }
    }

    struct Harness {
        producer: InternalLogsProducer,
        transport: Arc<Transport>,
        gate: tokio::sync::watch::Sender<bool>,
    }

    impl Harness {
        fn sent(&self) -> Sent {
            self.transport.sent.lock().unwrap().clone()
        }
    }

    fn harness(
        config: InternalLogsProducerConfig,
        statuses: Vec<anyhow::Result<u16>>,
        teams: Teams,
        open: bool,
    ) -> Harness {
        let (gate, rx) = tokio::sync::watch::channel(open);
        let transport = Arc::new(Transport {
            statuses: Mutex::new(statuses.into()),
            sent: Mutex::new(Vec::new()),
            gate: rx,
        });
        let producer = InternalLogsProducer::new(
            config,
            Arc::new(teams),
            transport.clone(),
            Arc::new(|| NOW_MS),
        );
        Harness {
            producer,
            transport,
            gate,
        }
    }

    fn teams() -> Teams {
        Teams {
            fail_first: Mutex::new(0),
            hang: false,
        }
    }

    fn config() -> InternalLogsProducerConfig {
        InternalLogsProducerConfig {
            url: URL.to_string(),
            signing_keys: KEY.to_string(),
            teams: "2".to_string(),
            retry_timeout: Duration::from_secs(60),
            ..Default::default()
        }
    }

    fn entry(team_id: i64, message: &str) -> InternalLogEntry {
        InternalLogEntry {
            team_id,
            log_source_id: "fn-1".to_string(),
            instance_id: "run-1".to_string(),
            timestamp_ms: NOW_MS + 123.0,
            level: "warn",
            message: message.to_string(),
        }
    }

    fn header<'a>(headers: &'a [(String, String)], name: &str) -> &'a str {
        &headers.iter().find(|(k, _)| k == name).unwrap().1
    }

    async fn settle() {
        for _ in 0..20 {
            tokio::task::yield_now().await;
        }
    }

    #[tokio::test(start_paused = true)]
    async fn sends_a_batch_the_logs_consumer_verifies_as_internal() {
        let h = harness(config(), vec![], teams(), true);
        h.producer
            .enqueue("hog_function", [entry(2, "Email step skipped")]);
        h.producer.flush();
        settle().await;

        let sent = h.sent();
        assert_eq!(sent.len(), 1);
        let (headers, body) = &sent[0];
        assert_eq!(header(headers, "Authorization"), "Bearer phc_team_2");
        let verifier = InternalLogsVerifier::new(KEY, "2", default_internal_source_policies());
        let internal = verifier
            .verify(
                Some(header(headers, INTERNAL_LOGS_HTTP_HEADER)),
                2,
                Some("2026-10-27T12:00:00.000Z"),
            )
            .expect("verifies");
        assert_eq!(internal.source, "hog_function");
        assert_eq!(
            body,
            concat!(
                r#"{"resourceLogs":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"posthog-internal-hog-functions"}}]},"#,
                r#""scopeLogs":[{"scope":{"name":"hog_function"},"logRecords":[{"timeUnixNano":"1793102400123000000","severityText":"WARN","severityNumber":13,"#,
                r#""body":{"stringValue":"Email step skipped"},"attributes":[{"key":"log_source_id","value":{"stringValue":"fn-1"}},{"key":"instance_id","value":{"stringValue":"run-1"}}]}]}]}]}"#
            )
        );
    }

    #[tokio::test(start_paused = true)]
    async fn sends_one_request_per_team_and_nothing_for_others() {
        let h = harness(
            InternalLogsProducerConfig {
                teams: "2,3".to_string(),
                ..config()
            },
            vec![],
            teams(),
            true,
        );
        h.producer.enqueue(
            "hog_function",
            [entry(2, "a"), entry(3, "b"), entry(2, "c"), entry(4, "d")],
        );
        h.producer.enqueue("no_such_source", [entry(2, "e")]);
        h.producer.flush();
        settle().await;
        let tokens: Vec<_> = h
            .sent()
            .iter()
            .map(|(headers, body)| {
                (
                    header(headers, "Authorization").to_string(),
                    body.matches("timeUnixNano").count(),
                )
            })
            .collect();
        assert_eq!(
            tokens,
            vec![
                ("Bearer phc_team_2".to_string(), 2),
                ("Bearer phc_team_3".to_string(), 1)
            ]
        );

        for disabled in [
            InternalLogsProducerConfig {
                url: String::new(),
                ..config()
            },
            InternalLogsProducerConfig {
                signing_keys: " ".to_string(),
                ..config()
            },
            InternalLogsProducerConfig {
                teams: String::new(),
                ..config()
            },
        ] {
            let h = harness(disabled, vec![], teams(), true);
            assert!(!h.producer.accepts(2));
            h.producer.enqueue("hog_function", [entry(2, "a")]);
            h.producer.flush();
            settle().await;
            assert!(h.sent().is_empty());
        }
    }

    #[tokio::test(start_paused = true)]
    async fn retries_only_what_can_succeed() {
        for (first, team_failures, expected_calls) in [
            (Some(Ok(503)), 0, 2),
            (Some(Ok(429)), 0, 2),
            (Some(Err(anyhow::anyhow!("connect ECONNREFUSED"))), 0, 2),
            (None, 1, 1),
            (Some(Ok(400)), 0, 1),
        ] {
            let h = harness(
                config(),
                first.into_iter().collect(),
                Teams {
                    fail_first: Mutex::new(team_failures),
                    hang: false,
                },
                true,
            );
            h.producer.enqueue("hog_function", [entry(2, "a")]);
            h.producer.flush();
            tokio::time::sleep(Duration::from_secs(10)).await;
            assert_eq!(h.sent().len(), expected_calls);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn gives_up_at_the_retry_timeout() {
        for hang in [false, true] {
            let statuses = (0..1000).map(|_| Ok(503)).collect();
            let h = harness(
                InternalLogsProducerConfig {
                    retry_timeout: Duration::from_secs(2),
                    ..config()
                },
                statuses,
                Teams {
                    fail_first: Mutex::new(0),
                    hang,
                },
                true,
            );
            h.producer.enqueue("hog_function", [entry(2, "a")]);
            h.producer.flush();
            tokio::time::sleep(Duration::from_secs(5)).await;
            let attempts = h.sent().len();
            tokio::time::sleep(Duration::from_secs(60)).await;
            assert_eq!(h.sent().len(), attempts);
            let state = h.producer.shared.state.lock().unwrap();
            assert!(state.is_idle());
            assert_eq!(state.buffered_bytes, 0);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn waits_for_a_request_slot_or_drops_when_the_buffer_is_full() {
        let message = "x".repeat(10_000);
        for (max_buffered_bytes, expected_calls) in [(64 * 1024 * 1024, 2), (15_000, 1)] {
            let h = harness(
                InternalLogsProducerConfig {
                    max_in_flight: 1,
                    max_buffered_bytes,
                    ..config()
                },
                vec![],
                teams(),
                false,
            );
            for _ in 0..3 {
                h.producer.enqueue("hog_function", [entry(2, &message)]);
                h.producer.flush();
                settle().await;
            }
            assert_eq!(h.sent().len(), 1);
            h.gate.send(true).unwrap();
            settle().await;
            assert_eq!(h.sent().len(), expected_calls);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn drain_sends_unflushed_entries_then_abandons_at_its_timeout() {
        let h = harness(config(), vec![], teams(), true);
        h.producer.enqueue("hog_function", [entry(2, "a")]);
        h.producer.drain(Duration::from_secs(10)).await;
        assert_eq!(h.sent().len(), 1);

        let h = harness(config(), vec![], teams(), false);
        h.producer.enqueue("hog_function", [entry(2, "a")]);
        h.producer.drain(Duration::from_secs(1)).await;
        h.producer.enqueue("hog_function", [entry(2, "b")]);
        h.gate.send(true).unwrap();
        tokio::time::sleep(Duration::from_secs(10)).await;
        assert_eq!(h.sent().len(), 1);
        assert!(h.producer.shared.state.lock().unwrap().waiting.is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn splits_large_batches_and_cuts_large_messages() {
        let h = harness(config(), vec![], teams(), true);
        let message = "x".repeat(10_000);
        h.producer
            .enqueue("hog_function", (0..250).map(|_| entry(2, &message)));
        h.producer.flush();
        settle().await;
        let sent = h.sent();
        assert!(sent.len() > 1);
        assert!(sent.iter().all(|(_, body)| body.len() < 2 * 1024 * 1024));
        let records: usize = sent
            .iter()
            .map(|(_, body)| body.matches("timeUnixNano").count())
            .sum();
        assert_eq!(records, 250);

        let mut long = "y".repeat(MAX_MESSAGE_LENGTH - 1);
        long.push('😀');
        let record = to_otlp_log_record(&entry(2, &long));
        assert!(record.contains(&format!("{}\u{FFFD}\"", "y".repeat(10))));
        assert!(record.len() < MAX_REQUEST_RECORD_BYTES);
    }
}
