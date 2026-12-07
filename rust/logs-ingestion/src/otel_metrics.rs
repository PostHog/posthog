//! `common/metrics/otel-metrics.ts`: OTLP/JSON push of cumulative counters to the PostHog metrics product (capture-logs `/v1/metrics`).
//!
//! Off unless both `OTEL_METRICS_EXPORT_URL` and `OTEL_METRICS_EXPORT_TOKEN` are set. The wire shape is what
//! `OtlpJsonMetricExporter` sends: one resource with `service.name`, `service.version` and `service.instance.id`,
//! the `logs-ingestion` scope, and monotonic sums with cumulative temporality.

use std::sync::{Arc, LazyLock, Mutex};
use std::time::Duration;

use crate::js::{json_stringify, JsObject, JsValue};
use crate::metric_rules::OtlpTransport;
use crate::rate_limiter::Clock;

const SCOPE_NAME: &str = "logs-ingestion";
const OTLP_TEMPORALITY_CUMULATIVE: f64 = 2.0;
/// The default `exportTimeoutMillis` of `PeriodicExportingMetricReader`.
const EXPORT_TIMEOUT: Duration = Duration::from_secs(30);

pub const PII_REPLACEMENTS_COUNTER: &str = "logs_pii_replacements_total";
const PII_REPLACEMENTS_DESCRIPTION: &str =
    "PII values replaced by the ingest scrubber, by pipeline source (logs | traces).";

#[derive(Debug, Clone, PartialEq)]
pub struct OtelMetricsConfig {
    pub url: String,
    pub token: String,
    pub service_name: String,
    pub service_version: String,
    pub instance_id: String,
    pub interval: Duration,
}

impl OtelMetricsConfig {
    pub fn enabled(&self) -> bool {
        !self.url.is_empty() && !self.token.is_empty()
    }
}

#[derive(Debug, Clone, PartialEq)]
struct Series {
    name: &'static str,
    description: &'static str,
    attributes: Vec<(&'static str, &'static str)>,
    value: f64,
    start_time_ms: f64,
}

/// Cumulative counters. A series starts at its first record and is never reset, so a failed export loses nothing.
#[derive(Default)]
pub struct CounterRegistry {
    series: Mutex<Vec<Series>>,
}

impl CounterRegistry {
    pub fn add(
        &self,
        name: &'static str,
        description: &'static str,
        attributes: &[(&'static str, &'static str)],
        value: f64,
        now_ms: f64,
    ) {
        let mut series = self.series.lock().unwrap();
        match series
            .iter_mut()
            .find(|s| s.name == name && s.attributes == attributes)
        {
            Some(s) => s.value += value,
            None => series.push(Series {
                name,
                description,
                attributes: attributes.to_vec(),
                value,
                start_time_ms: now_ms,
            }),
        }
    }

    fn snapshot(&self) -> Vec<Series> {
        self.series.lock().unwrap().clone()
    }
}

static REGISTRY: LazyLock<Arc<CounterRegistry>> = LazyLock::new(Default::default);

pub fn global_registry() -> Arc<CounterRegistry> {
    REGISTRY.clone()
}

fn now_ms() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as f64)
        .unwrap_or(0.0)
}

/// `recordPiiReplacements`: the source is the pipeline, `logs` or `traces`.
pub fn record_pii_replacements(source: &'static str, count: u64) {
    if count == 0 {
        return;
    }
    REGISTRY.add(
        PII_REPLACEMENTS_COUNTER,
        PII_REPLACEMENTS_DESCRIPTION,
        &[("source", source)],
        count as f64,
        now_ms(),
    );
}

fn object(entries: Vec<(&str, JsValue)>) -> JsValue {
    let mut o = JsObject::new();
    for (k, v) in entries {
        o.insert_str(k, v);
    }
    JsValue::Object(o)
}

fn string_attribute(key: &str, value: &str) -> JsValue {
    object(vec![
        ("key", JsValue::string(key)),
        (
            "value",
            object(vec![("stringValue", JsValue::string(value))]),
        ),
    ])
}

fn nanos(ms: f64) -> JsValue {
    JsValue::string(&(ms.trunc() as i128 * 1_000_000).to_string())
}

fn build_payload(config: &OtelMetricsConfig, series: &[Series], now_ms: f64) -> Option<String> {
    if series.is_empty() {
        return None;
    }
    let mut names: Vec<&'static str> = Vec::new();
    for s in series {
        if !names.contains(&s.name) {
            names.push(s.name);
        }
    }
    let metrics = names
        .into_iter()
        .map(|name| {
            let points: Vec<&Series> = series.iter().filter(|s| s.name == name).collect();
            let data_points = points
                .iter()
                .map(|s| {
                    object(vec![
                        (
                            "attributes",
                            JsValue::Array(
                                s.attributes
                                    .iter()
                                    .map(|(k, v)| string_attribute(k, v))
                                    .collect(),
                            ),
                        ),
                        ("startTimeUnixNano", nanos(s.start_time_ms)),
                        ("timeUnixNano", nanos(now_ms)),
                        ("asDouble", JsValue::Number(s.value)),
                    ])
                })
                .collect();
            object(vec![
                ("name", JsValue::string(name)),
                ("description", JsValue::string(points[0].description)),
                ("unit", JsValue::string("")),
                (
                    "sum",
                    object(vec![
                        ("dataPoints", JsValue::Array(data_points)),
                        (
                            "aggregationTemporality",
                            JsValue::Number(OTLP_TEMPORALITY_CUMULATIVE),
                        ),
                        ("isMonotonic", JsValue::Bool(true)),
                    ]),
                ),
            ])
        })
        .collect();
    let resource = object(vec![(
        "attributes",
        JsValue::Array(vec![
            string_attribute("service.name", &config.service_name),
            string_attribute("service.version", &config.service_version),
            // Per replica, so pods do not interleave their cumulative counters on one series.
            string_attribute("service.instance.id", &config.instance_id),
        ]),
    )]);
    let payload = object(vec![(
        "resourceMetrics",
        JsValue::Array(vec![object(vec![
            ("resource", resource),
            (
                "scopeMetrics",
                JsValue::Array(vec![object(vec![
                    ("scope", object(vec![("name", JsValue::string(SCOPE_NAME))])),
                    ("metrics", JsValue::Array(metrics)),
                ])]),
            ),
        ])]),
    )]);
    Some(json_stringify(&payload))
}

pub struct OtlpMetricsExporter {
    config: OtelMetricsConfig,
    transport: Arc<dyn OtlpTransport>,
    registry: Arc<CounterRegistry>,
    clock: Clock,
}

impl OtlpMetricsExporter {
    pub fn new(
        config: OtelMetricsConfig,
        transport: Arc<dyn OtlpTransport>,
        registry: Arc<CounterRegistry>,
        clock: Clock,
    ) -> Self {
        Self {
            config,
            transport,
            registry,
            clock,
        }
    }

    /// True when the export was accepted or there was nothing to send.
    pub async fn export(&self) -> bool {
        let Some(body) = build_payload(&self.config, &self.registry.snapshot(), (self.clock)())
        else {
            return true;
        };
        let headers = [
            ("Authorization", format!("Bearer {}", self.config.token)),
            ("Content-Type", "application/json".to_string()),
        ];
        match tokio::time::timeout(
            EXPORT_TIMEOUT,
            self.transport.post(&self.config.url, &headers, &body),
        )
        .await
        {
            Ok(Ok(status)) if (200..300).contains(&status) => true,
            Ok(Ok(status)) => {
                tracing::warn!(status, "OTLP JSON metrics export rejected");
                false
            }
            Ok(Err(error)) => {
                tracing::warn!(error = %error, "OTLP JSON metrics export failed");
                false
            }
            Err(_) => {
                tracing::warn!("OTLP JSON metrics export timed out");
                false
            }
        }
    }

    /// Exports every interval until the handle is aborted. Call `export` once more on shutdown.
    pub fn spawn(self: &Arc<Self>) -> tokio::task::JoinHandle<()> {
        let this = self.clone();
        tokio::spawn(async move {
            let mut ticker = tokio::time::interval(this.config.interval);
            ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            ticker.tick().await;
            loop {
                ticker.tick().await;
                this.export().await;
            }
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use async_trait::async_trait;

    type Posted = Vec<(Vec<(String, String)>, String)>;

    struct Recorder(Mutex<Posted>, Mutex<Vec<u16>>);

    #[async_trait]
    impl OtlpTransport for Recorder {
        async fn post(
            &self,
            url: &str,
            headers: &[(&str, String)],
            body: &str,
        ) -> anyhow::Result<u16> {
            assert_eq!(url, "http://capture-logs.local/v1/metrics");
            self.0.lock().unwrap().push((
                headers
                    .iter()
                    .map(|(k, v)| (k.to_string(), v.clone()))
                    .collect(),
                body.to_string(),
            ));
            Ok(self.1.lock().unwrap().pop().unwrap_or(200))
        }
    }

    fn config(url: &str, token: &str) -> OtelMetricsConfig {
        OtelMetricsConfig {
            url: url.to_string(),
            token: token.to_string(),
            service_name: "node-ingestion-logs".to_string(),
            service_version: "dev".to_string(),
            instance_id: "pod-0".to_string(),
            interval: Duration::from_secs(15),
        }
    }

    #[test]
    fn needs_both_url_and_token() {
        assert!(config("http://x", "t").enabled());
        assert!(!config("", "t").enabled());
        assert!(!config("http://x", "").enabled());
    }

    #[tokio::test]
    async fn exports_cumulative_sums_in_the_node_wire_shape() {
        let registry = Arc::new(CounterRegistry::default());
        let transport = Arc::new(Recorder(Mutex::new(vec![]), Mutex::new(vec![503])));
        let exporter = OtlpMetricsExporter::new(
            config("http://capture-logs.local/v1/metrics", "phc_test"),
            transport.clone(),
            registry.clone(),
            Arc::new(|| 1_700_000_015_000.0),
        );
        assert!(exporter.export().await, "nothing recorded, nothing sent");
        assert!(transport.0.lock().unwrap().is_empty());

        registry.add(
            PII_REPLACEMENTS_COUNTER,
            PII_REPLACEMENTS_DESCRIPTION,
            &[("source", "logs")],
            3.0,
            1_700_000_000_000.0,
        );
        assert!(!exporter.export().await);
        registry.add(
            PII_REPLACEMENTS_COUNTER,
            PII_REPLACEMENTS_DESCRIPTION,
            &[("source", "logs")],
            4.0,
            1_700_000_005_000.0,
        );
        assert!(exporter.export().await);

        let sent = transport.0.lock().unwrap().clone();
        assert_eq!(sent.len(), 2);
        let (headers, body) = &sent[1];
        assert_eq!(
            headers,
            &vec![
                ("Authorization".to_string(), "Bearer phc_test".to_string()),
                ("Content-Type".to_string(), "application/json".to_string()),
            ]
        );
        assert_eq!(
            body,
            concat!(
                r#"{"resourceMetrics":[{"resource":{"attributes":["#,
                r#"{"key":"service.name","value":{"stringValue":"node-ingestion-logs"}},"#,
                r#"{"key":"service.version","value":{"stringValue":"dev"}},"#,
                r#"{"key":"service.instance.id","value":{"stringValue":"pod-0"}}]},"#,
                r#""scopeMetrics":[{"scope":{"name":"logs-ingestion"},"metrics":[{"name":"logs_pii_replacements_total","#,
                r#""description":"PII values replaced by the ingest scrubber, by pipeline source (logs | traces).","unit":"","#,
                r#""sum":{"dataPoints":[{"attributes":[{"key":"source","value":{"stringValue":"logs"}}],"#,
                r#""startTimeUnixNano":"1700000000000000000","timeUnixNano":"1700000015000000000","asDouble":7}],"#,
                r#""aggregationTemporality":2,"isMonotonic":true}}]}]}]}"#
            )
        );
    }
}
