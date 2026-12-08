//! Node settings keep their Node name, default and parse. `LOGS_RUST_SHADOW_MODE` is the only setting Node does not have.

use std::time::Duration;

use crate::internal_logs_producer::InternalLogsProducerConfig;
use crate::js::{JsObject, JsValue};
use crate::otel_metrics::OtelMetricsConfig;
use crate::pipeline::LogsIngestionConsumerConfig;
use crate::transformations::{LogsTransformerConfig, LOG_ENTRIES_OUTPUT};

use super::consumer_telemetry::ConsumerTelemetry;
use super::node_env::{
    determine_node_env, get_bool, get_number, get_string, kafka_topic, override_with_env,
    rdkafka_from_env, Env, NodeEnv,
};
use super::redis_deps::connection_info;

pub const WARPSTREAM_LOGS_PRODUCER: &str = "WARPSTREAM_LOGS_PRODUCER";
pub const WARPSTREAM_INGESTION_PRODUCER: &str = "WARPSTREAM_INGESTION_PRODUCER";
pub const NODE_LOGS_GROUP_ID: &str = "ingestion-logs";
pub const NODE_TRACES_GROUP_ID: &str = "ingestion-traces";
pub const SHADOW_TOPIC_SUFFIX: &str = "_rust_shadow";
pub const SHADOW_GROUP_SUFFIX: &str = "-rust-shadow";
/// Node's `defaultConfig` has no `KAFKA_CONSUMER_*` key, so `skipKeysInDefaultConfig` skips none.
pub const NODE_DEFAULT_CONFIG_CONSUMER_KEYS: &[&str] = &[];
pub const SHADOW_MODE_KEY: &str = "LOGS_RUST_SHADOW_MODE";
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(60);
/// The `CDP_INTERNAL_LOGS_SOURCES` token that sends hog transformation logs to the logs product.
pub const HOG_FUNCTION_TRANSFORMATIONS_SWITCH: &str = "hog_function_transformations";

const PRODUCER_KEYS: &[(&str, &str)] = &[
    ("client.id", "CLIENT_ID"),
    ("metadata.broker.list", "METADATA_BROKER_LIST"),
    ("security.protocol", "SECURITY_PROTOCOL"),
    ("sasl.mechanisms", "SASL_MECHANISMS"),
    ("sasl.username", "SASL_USERNAME"),
    ("sasl.password", "SASL_PASSWORD"),
    ("compression.codec", "COMPRESSION_CODEC"),
    ("linger.ms", "LINGER_MS"),
    ("batch.size", "BATCH_SIZE"),
    (
        "queue.buffering.max.messages",
        "QUEUE_BUFFERING_MAX_MESSAGES",
    ),
    ("queue.buffering.max.kbytes", "QUEUE_BUFFERING_MAX_KBYTES"),
    (
        "enable.ssl.certificate.verification",
        "ENABLE_SSL_CERTIFICATE_VERIFICATION",
    ),
    ("enable.idempotence", "ENABLE_IDEMPOTENCE"),
    ("message.max.bytes", "MESSAGE_MAX_BYTES"),
    ("batch.num.messages", "BATCH_NUM_MESSAGES"),
    (
        "sticky.partitioning.linger.ms",
        "STICKY_PARTITIONING_LINGER_MS",
    ),
    (
        "topic.metadata.refresh.interval.ms",
        "TOPIC_METADATA_REFRESH_INTERVAL_MS",
    ),
    ("metadata.max.age.ms", "METADATA_MAX_AGE_MS"),
    ("message.send.max.retries", "RETRIES"),
    (
        "max.in.flight.requests.per.connection",
        "MAX_IN_FLIGHT_REQUESTS_PER_CONNECTION",
    ),
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConsumerKind {
    Logs,
    Traces,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RunMode {
    Primary,
    Shadow,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OutputRoute {
    pub output: &'static str,
    pub topic: String,
    pub producer: String,
}

#[derive(Debug, Clone)]
pub struct RedisTarget {
    pub url_or_host: String,
    pub port: Option<u16>,
    pub password: Option<String>,
    pub tls: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum QuotaCopyReadMode {
    Shadow,
    Live,
}

impl QuotaCopyReadMode {
    fn name(self) -> &'static str {
        match self {
            QuotaCopyReadMode::Shadow => "shadow",
            QuotaCopyReadMode::Live => "live",
        }
    }
}

#[derive(Debug, Clone)]
pub struct QuotaLimitingCopyConfig {
    pub mode: QuotaCopyReadMode,
    pub client: redis::Client,
}

#[derive(Debug, Clone)]
pub struct UsageConfig {
    pub addr: String,
    pub tls: bool,
    pub timeout: Duration,
    pub max_batch_size: usize,
    pub report_teams: String,
}

#[derive(Debug, Clone)]
pub struct ConsumerLoopConfig {
    pub batch_size: usize,
    pub batch_timeout: Duration,
    pub max_background_tasks: usize,
    pub background_task_timeout: Duration,
    pub telemetry: ConsumerTelemetry,
}

#[derive(Debug, Clone)]
pub struct TransformationsConfig {
    pub encryption_salt_keys: String,
    pub transformer: LogsTransformerConfig,
}

#[derive(Debug, Clone)]
pub struct ServiceConfig {
    pub kind: ConsumerKind,
    pub mode: RunMode,
    pub node_env: NodeEnv,
    pub node: JsObject,
    pub consumer: LogsIngestionConsumerConfig,
    pub group_id: String,
    pub input_topic: String,
    pub routes: Vec<OutputRoute>,
    pub metrics_export_url: String,
    pub kafka_consumer: Vec<(String, String)>,
    pub producers: Vec<(String, Vec<(String, String)>)>,
    pub kafka_client_rack: Option<String>,
    pub consumer_loop: ConsumerLoopConfig,
    pub database_reader_url: String,
    /// `None` in shadow mode, which opens no write pool.
    pub database_writer_url: Option<String>,
    pub pool_size: u32,
    pub posthog_redis: RedisTarget,
    /// `None` reads quota limits from the PostHog Redis only.
    pub quota_limiting_copy: Option<QuotaLimitingCopyConfig>,
    pub logs_redis: RedisTarget,
    pub usage: UsageConfig,
    pub http_port: u16,
    pub shutdown_timeout: Duration,
    pub transformations: TransformationsConfig,
    /// Set when the logs consumer sends function logs to the logs product.
    pub internal_logs: Option<InternalLogsProducerConfig>,
    pub otel_metrics: OtelMetricsConfig,
}

#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum ConfigError {
    #[error("PLUGIN_SERVER_MODE must be ingestion-logs or ingestion-traces, got {0:?}")]
    ConsumerKind(String),
    #[error("{SHADOW_MODE_KEY} must be true or false, got {0:?}")]
    ShadowMode(String),
    #[error("{0}")]
    Invalid(String),
}

fn s(v: &str) -> JsValue {
    JsValue::string(v)
}

fn n(v: f64) -> JsValue {
    JsValue::Number(v)
}

fn b(v: bool) -> JsValue {
    JsValue::Bool(v)
}

fn node_defaults(env: &Env) -> Vec<(String, JsValue)> {
    let node_env = determine_node_env(env);
    let prod = node_env == NodeEnv::Production;
    let off_in_prod = |_: ()| s(if prod { "" } else { "*" });
    let topic = |name: &str| s(&kafka_topic(env, name));
    let d: Vec<(&str, JsValue)> = vec![
        ("LOGS_INGESTION_CONSUMER_GROUP_ID", s(NODE_LOGS_GROUP_ID)),
        (
            "LOGS_INGESTION_CONSUMER_CONSUME_TOPIC",
            topic("logs_ingestion"),
        ),
        (
            "LOGS_INGESTION_CONSUMER_OVERFLOW_TOPIC",
            topic("logs_ingestion_overflow"),
        ),
        (
            "LOGS_INGESTION_CONSUMER_DLQ_TOPIC",
            topic("logs_ingestion_dlq"),
        ),
        (
            "LOGS_INGESTION_CONSUMER_CLICKHOUSE_TOPIC",
            topic("clickhouse_logs"),
        ),
        ("LOGS_REDIS_HOST", s("127.0.0.1")),
        ("LOGS_REDIS_PORT", n(6379.0)),
        ("LOGS_REDIS_PASSWORD", s("")),
        ("LOGS_REDIS_TLS", b(prod)),
        ("LOGS_LIMITER_ENABLED_TEAMS", off_in_prod(())),
        ("LOGS_LIMITER_DISABLED_FOR_TEAMS", s("")),
        ("LOGS_LIMITER_BUCKET_SIZE_KB", n(10000.0)),
        ("LOGS_LIMITER_REFILL_RATE_KB_PER_SECOND", n(1000.0)),
        ("LOGS_LIMITER_TTL_SECONDS", n(86400.0)),
        ("LOGS_LIMITER_TEAM_BUCKET_SIZE_KB", s("")),
        ("LOGS_LIMITER_TEAM_REFILL_RATE_KB_PER_SECOND", s("")),
        ("LOGS_SAMPLING_ENABLED_TEAMS", s("*")),
        ("LOGS_SAMPLING_KILLSWITCH", b(false)),
        ("LOGS_METRICS_RULES_ENABLED_TEAMS", off_in_prod(())),
        ("LOGS_METRICS_RULES_KILLSWITCH", b(false)),
        ("LOGS_METRICS_RULES_EXPORT_URL", s("")),
        ("LOGS_DEFAULT_METRIC_RULES_ENABLED_TEAMS", s("")),
        ("LOGS_METRICS_RULES_WINDOW_TEAMS", s("")),
        ("LOGS_METRICS_RULES_WINDOW_MS", n(60000.0)),
        ("LOGS_RETENTION_ENABLED_TEAMS", off_in_prod(())),
        ("LOGS_BACKFILL_ENABLED_TEAMS", off_in_prod(())),
        ("LOGS_RETENTION_KILLSWITCH", b(false)),
        ("LOGS_INTERNAL_INGESTION_ENABLED_TEAMS", s("")),
        ("LOGS_INTERNAL_INGESTION_SIGNING_KEYS", s("")),
        ("LOGS_INTERNAL_PRODUCER_URL", s("")),
        ("LOGS_INTERNAL_PRODUCER_TEAMS", s("")),
        ("LOGS_INTERNAL_PRODUCER_MAX_IN_FLIGHT", n(20.0)),
        (
            "LOGS_INTERNAL_PRODUCER_MAX_BUFFERED_BYTES",
            n(64.0 * 1024.0 * 1024.0),
        ),
        ("LOGS_INTERNAL_PRODUCER_RETRY_TIMEOUT_MS", n(300000.0)),
        ("CDP_INTERNAL_LOGS_SOURCES", s("")),
        ("OTEL_METRICS_EXPORT_URL", s("")),
        ("OTEL_METRICS_EXPORT_TOKEN", s("")),
        ("OTEL_METRICS_EXPORT_INTERVAL_MS", n(15000.0)),
        ("OTEL_SERVICE_NAME", JsValue::Null),
        ("LOGS_PATTERN_MASKING_ENABLED_TEAMS", s("")),
        ("LOGS_JSON_ATTRIBUTE_PARSING_ENABLED_TEAMS", s("")),
        ("LOGS_JSON_ATTRIBUTE_EXTRACTION_ENABLED_TEAMS", s("")),
        ("LOGS_BILLING_PRORATE_ENABLED", b(false)),
        ("LOGS_TRANSFORMATIONS_ENABLED_TEAMS", s("")),
        ("LOGS_TRANSFORMATIONS_KILLSWITCH", b(false)),
        ("LOGS_TRANSFORMATIONS_HOG_TIMEOUT_MS", n(10.0)),
        ("LOGS_TRANSFORMATIONS_MESSAGE_BUDGET_MS", n(100.0)),
        ("LOGS_TRANSFORMATIONS_BATCH_BUDGET_MS", n(2000.0)),
        ("LOGS_TRANSFORMATIONS_MAX_ERROR_LOGS_PER_FUNCTION", n(3.0)),
        (
            "SITE_URL",
            s(if node_env == NodeEnv::Development {
                "http://localhost:8000"
            } else {
                ""
            }),
        ),
        (
            "ENCRYPTION_SALT_KEYS",
            s(if prod {
                ""
            } else {
                "00beef0000beef0000beef0000beef00"
            }),
        ),
        ("REDIS_URL", s("redis://127.0.0.1")),
        (
            "TRACES_INGESTION_CONSUMER_GROUP_ID",
            s(NODE_TRACES_GROUP_ID),
        ),
        (
            "TRACES_INGESTION_CONSUMER_CONSUME_TOPIC",
            topic("ingestion-traces"),
        ),
        (
            "TRACES_INGESTION_CONSUMER_OVERFLOW_TOPIC",
            topic("ingestion-traces-overflow"),
        ),
        (
            "TRACES_INGESTION_CONSUMER_DLQ_TOPIC",
            topic("ingestion-traces-dlq"),
        ),
        (
            "TRACES_INGESTION_CONSUMER_CLICKHOUSE_TOPIC",
            topic("clickhouse_traces"),
        ),
        ("TRACES_REDIS_HOST", s("127.0.0.1")),
        ("TRACES_REDIS_PORT", n(6379.0)),
        ("TRACES_REDIS_PASSWORD", s("")),
        ("TRACES_REDIS_TLS", b(prod)),
        ("TRACES_LIMITER_ENABLED_TEAMS", off_in_prod(())),
        ("TRACES_LIMITER_DISABLED_FOR_TEAMS", s("")),
        ("TRACES_LIMITER_BUCKET_SIZE_KB", n(10000.0)),
        ("TRACES_LIMITER_REFILL_RATE_KB_PER_SECOND", n(1000.0)),
        ("TRACES_LIMITER_TTL_SECONDS", n(86400.0)),
        ("TRACES_LIMITER_TEAM_BUCKET_SIZE_KB", s("")),
        ("TRACES_LIMITER_TEAM_REFILL_RATE_KB_PER_SECOND", s("")),
        ("TRACES_METRICS_RULES_ENABLED_TEAMS", off_in_prod(())),
        ("TRACES_METRICS_RULES_KILLSWITCH", b(false)),
        ("TRACES_METRICS_RULES_EXPORT_URL", s("")),
        ("TRACES_DEFAULT_METRIC_RULES_ENABLED_TEAMS", s("")),
        ("TRACES_RETENTION_ENABLED_TEAMS", off_in_prod(())),
        ("TRACES_RETENTION_KILLSWITCH", b(false)),
        (
            "LOGS_INGESTION_OUTPUT_APP_METRICS_TOPIC",
            topic("clickhouse_app_metrics2"),
        ),
        (
            "LOGS_INGESTION_OUTPUT_APP_METRICS_PRODUCER",
            s(WARPSTREAM_INGESTION_PRODUCER),
        ),
        (
            "LOGS_INGESTION_OUTPUT_LOG_ENTRIES_TOPIC",
            topic("log_entries"),
        ),
        (
            "LOGS_INGESTION_OUTPUT_LOG_ENTRIES_PRODUCER",
            s(WARPSTREAM_INGESTION_PRODUCER),
        ),
        (
            "LOGS_INGESTION_OUTPUT_LOGS_PRODUCER",
            s(WARPSTREAM_LOGS_PRODUCER),
        ),
        (
            "LOGS_INGESTION_OUTPUT_DLQ_PRODUCER",
            s(WARPSTREAM_LOGS_PRODUCER),
        ),
        (
            "DATABASE_URL",
            s(match node_env {
                NodeEnv::Test => "postgres://posthog:posthog@localhost:5432/test_posthog",
                NodeEnv::Development => "postgres://posthog:posthog@localhost:5432/posthog",
                NodeEnv::Production => "",
            }),
        ),
        ("DATABASE_READONLY_URL", s("")),
        ("POSTGRES_CONNECTION_POOL_SIZE", n(10.0)),
        ("POSTHOG_REDIS_HOST", s("")),
        ("POSTHOG_REDIS_PORT", n(6379.0)),
        ("POSTHOG_REDIS_PASSWORD", s("")),
        ("QUOTA_LIMITING_REDIS_URL", s("")),
        ("QUOTA_LIMITING_REDIS_READ_MODE", s("disabled")),
        (
            "USAGE_INGESTION_ADDR",
            s(if node_env == NodeEnv::Development {
                "localhost:7143"
            } else {
                ""
            }),
        ),
        ("USAGE_INGESTION_TLS", b(false)),
        ("USAGE_INGESTION_TIMEOUT_MS", n(5000.0)),
        ("USAGE_INGESTION_MAX_BATCH_SIZE", n(500.0)),
        ("USAGE_INGESTION_REPORT_TEAMS", s("")),
        ("CONSUMER_BATCH_SIZE", n(500.0)),
        ("CONSUMER_MAX_BACKGROUND_TASKS", n(1.0)),
        ("CONSUMER_BACKGROUND_TASK_TIMEOUT_MS", n(60000.0)),
        ("HTTP_SERVER_PORT", n(6738.0)),
        ("KAFKA_CLIENT_RACK", s("")),
    ];
    let mut d: Vec<(String, JsValue)> = d.into_iter().map(|(k, v)| (k.to_string(), v)).collect();
    for prefix in [
        "KAFKA_WARPSTREAM_LOGS_PRODUCER_",
        "KAFKA_WARPSTREAM_INGESTION_PRODUCER_",
    ] {
        for (_, suffix) in PRODUCER_KEYS {
            d.push((format!("{prefix}{suffix}"), s("")));
        }
    }
    d
}

fn positive(config: &JsObject, key: &str) -> Result<f64, ConfigError> {
    let v = get_number(config, key);
    if v.is_finite() && v > 0.0 {
        Ok(v)
    } else {
        Err(ConfigError::Invalid(format!(
            "{key} must be a positive number"
        )))
    }
}

/// These URLs receive a token or a signature, so they must be plain http(s) with no userinfo.
fn credential_url(config: &JsObject, key: &str) -> Result<String, ConfigError> {
    let url = get_string(config, key);
    if url.is_empty() {
        return Ok(url);
    }
    match reqwest::Url::parse(&url) {
        Ok(parsed)
            if matches!(parsed.scheme(), "http" | "https")
                && parsed.username().is_empty()
                && parsed.password().is_none() =>
        {
            Ok(url)
        }
        _ => Err(ConfigError::Invalid(format!(
            "{key} must be an http(s) URL without userinfo"
        ))),
    }
}

/// Unset or empty means shadow, so a copied Node deployment cannot start as primary by accident.
pub fn run_mode(env: &Env) -> Result<RunMode, ConfigError> {
    let raw = env.get(SHADOW_MODE_KEY).map(|v| v.trim()).unwrap_or("");
    match raw.to_lowercase().as_str() {
        "" | "y" | "yes" | "t" | "true" | "on" | "1" => Ok(RunMode::Shadow),
        "n" | "no" | "f" | "false" | "off" | "0" => Ok(RunMode::Primary),
        _ => Err(ConfigError::ShadowMode(raw.to_string())),
    }
}

/// As in Node's `createQuotaLimiting`, a bad value logs an error and reads shared Redis only, so it never stops startup.
fn quota_limiting_copy(mode: &str, url: &str) -> Option<QuotaLimitingCopyConfig> {
    let copy = parse_quota_limiting_copy(mode, url);
    let read_mode = copy.as_ref().map_or("disabled", |copy| copy.mode.name());
    tracing::info!(mode = read_mode, "[QuotaLimiting] Quota limits read mode");
    copy
}

fn parse_quota_limiting_copy(mode: &str, url: &str) -> Option<QuotaLimitingCopyConfig> {
    let read_mode = match mode {
        "disabled" => return None,
        "shadow" => QuotaCopyReadMode::Shadow,
        "live" => QuotaCopyReadMode::Live,
        _ => {
            tracing::error!(
                mode,
                "[QuotaLimiting] QUOTA_LIMITING_REDIS_READ_MODE must be disabled, shadow or live; reading quota limits from shared Redis only"
            );
            return None;
        }
    };
    if url.is_empty() {
        tracing::error!("[QuotaLimiting] QUOTA_LIMITING_REDIS_READ_MODE is {mode} but QUOTA_LIMITING_REDIS_URL is empty; reading quota limits from shared Redis only");
        return None;
    }
    let target = RedisTarget {
        url_or_host: url.to_string(),
        port: None,
        password: None,
        tls: false,
    };
    let client = connection_info(&target)
        .ok()
        .and_then(|info| redis::Client::open(info).ok());
    let Some(client) = client else {
        tracing::error!("[QuotaLimiting] QUOTA_LIMITING_REDIS_READ_MODE is {mode} but QUOTA_LIMITING_REDIS_URL is not a valid Redis URL; reading quota limits from shared Redis only");
        return None;
    };
    Some(QuotaLimitingCopyConfig {
        mode: read_mode,
        client,
    })
}

fn shadow_route(route: OutputRoute) -> OutputRoute {
    OutputRoute {
        topic: format!("{}{SHADOW_TOPIC_SUFFIX}", route.topic),
        ..route
    }
}

impl ServiceConfig {
    pub fn from_env(env: &Env) -> Result<Self, ConfigError> {
        let kind = match env.get("PLUGIN_SERVER_MODE").map(String::as_str) {
            Some("ingestion-logs") => ConsumerKind::Logs,
            Some("ingestion-traces") => ConsumerKind::Traces,
            other => return Err(ConfigError::ConsumerKind(other.unwrap_or("").to_string())),
        };
        let mode = run_mode(env)?;
        let node_env = determine_node_env(env);
        let defaults = node_defaults(env);
        let defaults: Vec<(&str, JsValue)> = defaults
            .iter()
            .map(|(k, v)| (k.as_str(), v.clone()))
            .collect();
        let node = override_with_env(&defaults, env);
        let p = match kind {
            ConsumerKind::Logs => "LOGS",
            ConsumerKind::Traces => "TRACES",
        };
        let consumer = match kind {
            ConsumerKind::Logs => LogsIngestionConsumerConfig::from_logs_config(&node),
            ConsumerKind::Traces => LogsIngestionConsumerConfig::from_traces_config(&node),
        };
        let input_topic = get_string(&node, &format!("{p}_INGESTION_CONSUMER_CONSUME_TOPIC"));
        let mut production_routes = vec![
            OutputRoute {
                output: crate::pipeline::LOGS_OUTPUT,
                topic: get_string(&node, &format!("{p}_INGESTION_CONSUMER_CLICKHOUSE_TOPIC")),
                producer: get_string(&node, "LOGS_INGESTION_OUTPUT_LOGS_PRODUCER"),
            },
            OutputRoute {
                output: crate::pipeline::LOGS_DLQ_OUTPUT,
                topic: get_string(&node, &format!("{p}_INGESTION_CONSUMER_DLQ_TOPIC")),
                producer: get_string(&node, "LOGS_INGESTION_OUTPUT_DLQ_PRODUCER"),
            },
            OutputRoute {
                output: crate::pipeline::app_metrics::APP_METRICS_OUTPUT,
                topic: get_string(&node, "LOGS_INGESTION_OUTPUT_APP_METRICS_TOPIC"),
                producer: get_string(&node, "LOGS_INGESTION_OUTPUT_APP_METRICS_PRODUCER"),
            },
        ];
        // Only the logs server builds the transformer. Shadow mode has no `log_entries` topic and drops function logs.
        if kind == ConsumerKind::Logs && mode == RunMode::Primary {
            production_routes.push(OutputRoute {
                output: LOG_ENTRIES_OUTPUT,
                topic: get_string(&node, "LOGS_INGESTION_OUTPUT_LOG_ENTRIES_TOPIC"),
                producer: get_string(&node, "LOGS_INGESTION_OUTPUT_LOG_ENTRIES_PRODUCER"),
            });
        }
        let node_group = get_string(&node, &format!("{p}_INGESTION_CONSUMER_GROUP_ID"));
        let (group_id, routes) = match mode {
            RunMode::Primary => (node_group, production_routes),
            RunMode::Shadow => (
                format!("{node_group}{SHADOW_GROUP_SUFFIX}"),
                production_routes.into_iter().map(shadow_route).collect(),
            ),
        };
        for route in &routes {
            if route.producer != WARPSTREAM_LOGS_PRODUCER
                && route.producer != WARPSTREAM_INGESTION_PRODUCER
            {
                return Err(ConfigError::Invalid(format!(
                    "unknown producer {:?} for output {}",
                    route.producer, route.output
                )));
            }
        }
        let mut producers = Vec::new();
        for (name, prefix) in [
            (WARPSTREAM_LOGS_PRODUCER, "KAFKA_WARPSTREAM_LOGS_PRODUCER_"),
            (
                WARPSTREAM_INGESTION_PRODUCER,
                "KAFKA_WARPSTREAM_INGESTION_PRODUCER_",
            ),
        ] {
            let values = PRODUCER_KEYS
                .iter()
                .filter_map(|(rdkafka, suffix)| {
                    let v = get_string(&node, &format!("{prefix}{suffix}"));
                    (!v.is_empty()).then(|| (rdkafka.to_string(), v))
                })
                .collect();
            producers.push((name.to_string(), values));
        }
        let redis_target =
            |host_key: &str, port_key: &str, tls_key: Option<&str>, password_key: Option<&str>| {
                let host = get_string(&node, host_key);
                if host.is_empty() {
                    RedisTarget {
                        url_or_host: get_string(&node, "REDIS_URL"),
                        port: None,
                        password: None,
                        tls: false,
                    }
                } else {
                    RedisTarget {
                        url_or_host: host,
                        port: Some(get_number(&node, port_key) as u16),
                        password: password_key
                            .map(|k| get_string(&node, k))
                            .filter(|p| !p.is_empty()),
                        tls: tls_key.is_some_and(|k| get_bool(&node, k)),
                    }
                }
            };
        // Node passes no password for the logs Redis, only host, port and TLS. The shadow keeps its buckets under its own key root there.
        let logs_redis = redis_target(
            &format!("{p}_REDIS_HOST"),
            &format!("{p}_REDIS_PORT"),
            Some(&format!("{p}_REDIS_TLS")),
            None,
        );
        let posthog_redis = redis_target(
            "POSTHOG_REDIS_HOST",
            "POSTHOG_REDIS_PORT",
            None,
            Some("POSTHOG_REDIS_PASSWORD"),
        );
        let quota_limiting_copy = quota_limiting_copy(
            &get_string(&node, "QUOTA_LIMITING_REDIS_READ_MODE"),
            &get_string(&node, "QUOTA_LIMITING_REDIS_URL"),
        );
        let database_url = get_string(&node, "DATABASE_URL").trim().to_string();
        let readonly_url = get_string(&node, "DATABASE_READONLY_URL")
            .trim()
            .to_string();
        if database_url.is_empty() && readonly_url.is_empty() {
            return Err(ConfigError::Invalid("DATABASE_URL is required".to_string()));
        }
        let database_reader_url = if readonly_url.is_empty() {
            database_url.clone()
        } else {
            readonly_url
        };
        let database_writer_url = match mode {
            RunMode::Primary if database_url.is_empty() => {
                return Err(ConfigError::Invalid("DATABASE_URL is required".to_string()))
            }
            RunMode::Primary => Some(database_url),
            RunMode::Shadow => None,
        };
        let usage = UsageConfig {
            addr: get_string(&node, "USAGE_INGESTION_ADDR"),
            tls: get_bool(&node, "USAGE_INGESTION_TLS"),
            timeout: Duration::from_millis(positive(&node, "USAGE_INGESTION_TIMEOUT_MS")? as u64),
            max_batch_size: positive(&node, "USAGE_INGESTION_MAX_BATCH_SIZE")? as usize,
            report_teams: get_string(&node, "USAGE_INGESTION_REPORT_TEAMS"),
        };
        let rack = get_string(&node, "KAFKA_CLIENT_RACK");
        let transformations = TransformationsConfig {
            encryption_salt_keys: get_string(&node, "ENCRYPTION_SALT_KEYS"),
            transformer: LogsTransformerConfig {
                site_url: get_string(&node, "SITE_URL"),
                hog_timeout_ms: get_number(&node, "LOGS_TRANSFORMATIONS_HOG_TIMEOUT_MS"),
                message_budget_ms: get_number(&node, "LOGS_TRANSFORMATIONS_MESSAGE_BUDGET_MS"),
                batch_budget_ms: get_number(&node, "LOGS_TRANSFORMATIONS_BATCH_BUDGET_MS"),
                // A task past its timeout replays the batch, so half of that time stays for the rest of the batch.
                batch_deadline_ms: get_number(&node, "CONSUMER_BACKGROUND_TASK_TIMEOUT_MS") / 2.0,
                max_error_logs_per_function_per_message: get_number(
                    &node,
                    "LOGS_TRANSFORMATIONS_MAX_ERROR_LOGS_PER_FUNCTION",
                )
                .max(0.0) as usize,
            },
        };
        let internal_logs = (kind == ConsumerKind::Logs
            && get_string(&node, "CDP_INTERNAL_LOGS_SOURCES")
                .split(',')
                .any(|source| source.trim() == HOG_FUNCTION_TRANSFORMATIONS_SWITCH))
        .then(|| -> Result<_, ConfigError> {
            Ok(InternalLogsProducerConfig {
                url: credential_url(&node, "LOGS_INTERNAL_PRODUCER_URL")?,
                signing_keys: get_string(&node, "LOGS_INTERNAL_INGESTION_SIGNING_KEYS"),
                teams: get_string(&node, "LOGS_INTERNAL_PRODUCER_TEAMS"),
                max_in_flight: get_number(&node, "LOGS_INTERNAL_PRODUCER_MAX_IN_FLIGHT").max(0.0)
                    as usize,
                max_buffered_bytes: get_number(&node, "LOGS_INTERNAL_PRODUCER_MAX_BUFFERED_BYTES")
                    .max(0.0) as usize,
                retry_timeout: Duration::from_millis(
                    get_number(&node, "LOGS_INTERNAL_PRODUCER_RETRY_TIMEOUT_MS").max(0.0) as u64,
                ),
            })
        })
        .transpose()?;
        let otel_metrics = OtelMetricsConfig {
            url: credential_url(&node, "OTEL_METRICS_EXPORT_URL")?,
            token: get_string(&node, "OTEL_METRICS_EXPORT_TOKEN"),
            service_name: match node.get("OTEL_SERVICE_NAME") {
                Some(JsValue::String(name)) => name.to_utf8_lossy().into_owned(),
                _ => format!(
                    "node-{}",
                    env.get("PLUGIN_SERVER_MODE")
                        .map_or("nodejs", String::as_str)
                ),
            },
            service_version: env
                .get("COMMIT_SHA")
                .cloned()
                .unwrap_or_else(|| "dev".to_string()),
            instance_id: super::kafka_outputs::hostname(),
            interval: Duration::from_millis(
                (positive(&node, "OTEL_METRICS_EXPORT_INTERVAL_MS")? as u64).max(1),
            ),
        };
        Ok(Self {
            internal_logs,
            otel_metrics,
            kind,
            mode,
            node_env,
            metrics_export_url: get_string(&node, &format!("{p}_METRICS_RULES_EXPORT_URL")),
            kafka_consumer: rdkafka_from_env(
                env,
                "KAFKA_CONSUMER_",
                NODE_DEFAULT_CONFIG_CONSUMER_KEYS,
            ),
            consumer_loop: ConsumerLoopConfig {
                batch_size: positive(&node, "CONSUMER_BATCH_SIZE")? as usize,
                batch_timeout: Duration::from_millis(500),
                max_background_tasks: positive(&node, "CONSUMER_MAX_BACKGROUND_TASKS")? as usize,
                background_task_timeout: Duration::from_millis(positive(
                    &node,
                    "CONSUMER_BACKGROUND_TASK_TIMEOUT_MS",
                )? as u64),
                telemetry: ConsumerTelemetry::new(
                    &input_topic,
                    &group_id,
                    &super::kafka_outputs::hostname(),
                ),
            },
            database_reader_url,
            database_writer_url,
            pool_size: positive(&node, "POSTGRES_CONNECTION_POOL_SIZE")? as u32,
            usage,
            http_port: positive(&node, "HTTP_SERVER_PORT")? as u16,
            kafka_client_rack: (!rack.is_empty()).then_some(rack),
            shutdown_timeout: SHUTDOWN_TIMEOUT,
            transformations,
            group_id,
            input_topic,
            routes,
            producers,
            logs_redis,
            posthog_redis,
            quota_limiting_copy,
            consumer,
            node,
        })
    }

    pub fn route(&self, output: &str) -> Option<&OutputRoute> {
        self.routes.iter().find(|r| r.output == output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env(pairs: &[(&str, &str)]) -> Env {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    fn node_env(extra: &[(&str, &str)]) -> Env {
        let mut e = env(&[
            ("PLUGIN_SERVER_MODE", "ingestion-logs"),
            ("DATABASE_URL", "postgres://x"),
            ("LOGS_REDIS_HOST", "logs-redis"),
        ]);
        e.extend(extra.iter().map(|(k, v)| (k.to_string(), v.to_string())));
        e
    }

    fn topics(c: &ServiceConfig) -> Vec<(&str, &str, &str)> {
        c.routes
            .iter()
            .map(|r| (r.output, r.topic.as_str(), r.producer.as_str()))
            .collect()
    }

    #[test]
    fn a_node_env_runs_as_a_shadow_with_suffixed_group_and_outputs() {
        let c = ServiceConfig::from_env(&node_env(&[
            ("LOGS_INGESTION_CONSUMER_GROUP_ID", "custom-group"),
            ("LOGS_INGESTION_OUTPUT_APP_METRICS_TOPIC", "custom_metrics"),
        ]))
        .unwrap();
        assert_eq!(c.mode, RunMode::Shadow);
        assert_eq!(c.group_id, "custom-group-rust-shadow");
        assert_eq!(c.input_topic, "logs_ingestion");
        assert_eq!(
            topics(&c),
            vec![
                (
                    "logs",
                    "clickhouse_logs_rust_shadow",
                    WARPSTREAM_LOGS_PRODUCER
                ),
                (
                    "logs_dlq",
                    "logs_ingestion_dlq_rust_shadow",
                    WARPSTREAM_LOGS_PRODUCER
                ),
                (
                    "app_metrics",
                    "custom_metrics_rust_shadow",
                    WARPSTREAM_INGESTION_PRODUCER
                ),
            ]
        );
        assert_eq!(c.logs_redis.url_or_host, "logs-redis");
        assert_eq!(c.database_reader_url, "postgres://x");
        assert_eq!(c.database_writer_url, None);

        let replica = ServiceConfig::from_env(&node_env(&[(
            "DATABASE_READONLY_URL",
            "postgres://replica",
        )]))
        .unwrap();
        assert_eq!(replica.database_reader_url, "postgres://replica");
    }

    #[test]
    fn only_an_explicit_false_selects_primary() {
        for (value, expected) in [
            ("", Ok(RunMode::Shadow)),
            ("true", Ok(RunMode::Shadow)),
            (" TRUE ", Ok(RunMode::Shadow)),
            ("false", Ok(RunMode::Primary)),
            ("0", Ok(RunMode::Primary)),
            ("fals", Err(ConfigError::ShadowMode("fals".into()))),
        ] {
            assert_eq!(
                run_mode(&env(&[(SHADOW_MODE_KEY, value)])),
                expected,
                "{value:?}"
            );
        }
        assert_eq!(run_mode(&env(&[])), Ok(RunMode::Shadow));
    }

    #[test]
    fn primary_config_matches_node_defaults() {
        let c = ServiceConfig::from_env(&env(&[
            ("PLUGIN_SERVER_MODE", "ingestion-traces"),
            (SHADOW_MODE_KEY, "false"),
            ("DATABASE_URL", "postgres://x"),
            ("TRACES_LIMITER_BUCKET_SIZE_KB", "2.5"),
        ]))
        .unwrap();
        assert_eq!(c.group_id, NODE_TRACES_GROUP_ID);
        assert_eq!(c.input_topic, "ingestion-traces");
        assert_eq!(c.route("logs").unwrap().topic, "clickhouse_traces");
        assert_eq!(c.route("logs_dlq").unwrap().topic, "ingestion-traces-dlq");
        assert_eq!(
            c.route("app_metrics").unwrap().topic,
            "clickhouse_app_metrics2"
        );
        assert_eq!(c.consumer.limiter_bucket_size_kb, 2.5);
        assert_eq!(c.consumer.limiter_enabled_teams, "");
        assert!(c.logs_redis.tls);
        assert_eq!(c.consumer_loop.max_background_tasks, 1);
        assert_eq!(c.database_writer_url.as_deref(), Some("postgres://x"));

        let logs = ServiceConfig::from_env(&env(&[
            ("PLUGIN_SERVER_MODE", "ingestion-logs"),
            (SHADOW_MODE_KEY, "false"),
            ("DATABASE_URL", "postgres://x"),
            ("LOGS_TRANSFORMATIONS_ENABLED_TEAMS", "2"),
        ]))
        .unwrap();
        assert_eq!(logs.route("log_entries").unwrap().topic, "log_entries");
        assert_eq!(logs.transformations.transformer.hog_timeout_ms, 10.0);
        assert!(c.route("log_entries").is_none());
        let no_writer = ServiceConfig::from_env(&env(&[
            ("PLUGIN_SERVER_MODE", "ingestion-logs"),
            (SHADOW_MODE_KEY, "false"),
            ("DATABASE_READONLY_URL", "postgres://replica"),
        ]))
        .unwrap_err();
        assert_eq!(
            no_writer,
            ConfigError::Invalid("DATABASE_URL is required".into())
        );
    }

    #[derive(Clone, Default)]
    struct CapturedLogs(std::sync::Arc<std::sync::Mutex<Vec<u8>>>);

    impl std::io::Write for CapturedLogs {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(bytes);
            Ok(bytes.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    fn config_and_logs(extra: &[(&str, &str)]) -> (ServiceConfig, String) {
        // With one live dispatcher, tracing caches `never` for a callsite that first fires on another test's thread, which
        // hides the read mode line below. A second live dispatcher makes tracing ask every live subscriber instead.
        let _second_dispatcher = tracing::Dispatch::new(tracing::subscriber::NoSubscriber::new());
        let logs = CapturedLogs::default();
        let writer = logs.clone();
        let subscriber = tracing_subscriber::fmt()
            .json()
            .with_writer(move || writer.clone())
            .finish();
        let config = tracing::subscriber::with_default(subscriber, || {
            ServiceConfig::from_env(&node_env(extra)).unwrap()
        });
        let text = String::from_utf8(logs.0.lock().unwrap().clone()).unwrap();
        (config, text)
    }

    fn error_lines(logs: &str) -> usize {
        logs.lines()
            .filter(|line| line.contains(r#""level":"ERROR""#))
            .count()
    }

    fn read_mode_lines(logs: &str) -> Vec<&str> {
        logs.lines()
            .filter(|line| line.contains("Quota limits read mode"))
            .collect()
    }

    #[test]
    fn a_bad_quota_copy_setting_logs_an_error_and_reads_shared_redis_only() {
        const COPY_URL: &str = "rediss://copy.example.com:6379";
        let cases = [
            ("disabled", COPY_URL, None, 0),
            ("shadow", COPY_URL, Some(QuotaCopyReadMode::Shadow), 0),
            ("live", COPY_URL, Some(QuotaCopyReadMode::Live), 0),
            ("Live", COPY_URL, None, 1),
            ("live ", COPY_URL, None, 1),
            ("enabled", COPY_URL, None, 1),
            ("", COPY_URL, None, 1),
            ("shadow", "", None, 1),
            ("live", "", None, 1),
            ("shadow", "rediss://[broken", None, 1),
            ("live", "rediss://copy:notaport", None, 1),
        ];
        for (mode, url, read_mode, errors) in cases {
            let (config, logs) = config_and_logs(&[
                ("QUOTA_LIMITING_REDIS_READ_MODE", mode),
                ("QUOTA_LIMITING_REDIS_URL", url),
            ]);
            assert_eq!(
                (
                    config.quota_limiting_copy.map(|copy| copy.mode),
                    error_lines(&logs),
                    !url.is_empty() && logs.contains(url),
                    read_mode_lines(&logs)
                        .iter()
                        .map(|line| line.contains(&format!(
                            r#""mode":"{}""#,
                            read_mode.map_or("disabled", QuotaCopyReadMode::name)
                        )))
                        .collect::<Vec<_>>(),
                ),
                (read_mode, errors, false, vec![true]),
                "mode {mode:?} with url {url:?}"
            );
        }
        let (unset, logs) = config_and_logs(&[]);
        assert_eq!(
            (
                unset.quota_limiting_copy.is_none(),
                error_lines(&logs),
                read_mode_lines(&logs)
                    .iter()
                    .map(|line| line.contains(r#""mode":"disabled""#))
                    .collect::<Vec<_>>(),
            ),
            (true, 0, vec![true])
        );
    }

    #[test]
    fn internal_logs_and_otel_push_follow_the_node_switches() {
        let c = ServiceConfig::from_env(&node_env(&[])).unwrap();
        assert_eq!(c.internal_logs, None);
        assert!(!c.otel_metrics.enabled());
        assert_eq!(c.otel_metrics.interval, Duration::from_millis(15000));
        assert_eq!(c.otel_metrics.service_name, "node-ingestion-logs");

        let c = ServiceConfig::from_env(&node_env(&[
            (
                "CDP_INTERNAL_LOGS_SOURCES",
                "hog_function, hog_function_transformations",
            ),
            (
                "LOGS_INTERNAL_PRODUCER_URL",
                "http://capture-logs/i/v1/logs",
            ),
            ("LOGS_INTERNAL_PRODUCER_TEAMS", "2"),
            ("OTEL_METRICS_EXPORT_URL", "http://capture-logs/v1/metrics"),
            ("OTEL_METRICS_EXPORT_TOKEN", "phc_x"),
            ("OTEL_SERVICE_NAME", "logs-rust"),
            ("LOGS_METRICS_RULES_WINDOW_TEAMS", "2"),
        ]))
        .unwrap();
        let producer = c.internal_logs.unwrap();
        assert_eq!(producer.teams, "2");
        assert_eq!(producer.max_in_flight, 20);
        assert_eq!(producer.retry_timeout, Duration::from_millis(300_000));
        assert!(c.otel_metrics.enabled());
        assert_eq!(c.otel_metrics.service_name, "logs-rust");
        assert_eq!(c.consumer.metrics_rules_window_teams, "2");
        assert_eq!(c.consumer.metrics_rules_window_ms, 60000.0);
    }

    #[test]
    fn credential_urls_reject_userinfo_and_other_schemes() {
        for url in [
            "http://capture-logs@attacker.example/i/v1/logs",
            "http://user:pass@capture-logs/i/v1/logs",
            "file:///etc/passwd",
        ] {
            for key in ["LOGS_INTERNAL_PRODUCER_URL", "OTEL_METRICS_EXPORT_URL"] {
                let env = node_env(&[
                    ("CDP_INTERNAL_LOGS_SOURCES", "hog_function_transformations"),
                    (key, url),
                ]);
                assert!(ServiceConfig::from_env(&env).is_err(), "{key}={url}");
            }
        }
    }
}
