//! OTLP metrics handler. Copied from `capture_logs::service::export_metrics_http`
//! so the series label gate can run between row building and the Kafka write
//! without a change to capture-logs. Parsing and flattening still come from the
//! capture-logs library.

use std::fs::File;
use std::io::Write;
use std::sync::Arc;

use axum::{
    extract::Query,
    extract::State,
    http::{HeaderMap, StatusCode},
    response::{Json, Response},
};
use bytes::Bytes;
use capture_logs::authorizer::{Authorizer, Signal};
use capture_logs::kafka::KafkaSink;
use capture_logs::log_record::instrumentation_scope_name;
use capture_logs::metric_record::{
    extract_resource_attributes, flatten_metric_converted, sum_kafka_metric_row_bytes,
    KafkaMetricRow,
};
use capture_logs::service::{
    check_metrics_expansion, export_success_response, parse_otel_metrics_message,
};
use common_compression::{decompress_gzip_capped, has_gzip_magic_header, CompressionError};
use opentelemetry_proto::tonic::collector::metrics::v1::ExportMetricsServiceRequest;
use prost::Message;
use serde::Deserialize;
use serde_json::json;
use tracing::{debug, error, instrument};

use crate::k8s_resource_attributes::K8sResourceAttributes;
use crate::label_cardinality::{LabelCardinality, Source};
use crate::series_label_gate::SeriesLabelGate;

#[derive(Clone)]
pub struct MetricsService {
    pub(crate) sink: KafkaSink,
    pub(crate) authorizer: Authorizer,
    pub(crate) max_request_body_size_bytes: usize,
    pub(crate) max_expanded_request_bytes: usize,
    pub(crate) remote_write_max_expanded_bytes: u64,
    pub(crate) series_label_gate: Arc<SeriesLabelGate>,
    pub(crate) label_cardinality: Arc<LabelCardinality>,
    pub(crate) k8s_resource_attributes: Arc<K8sResourceAttributes>,
    pub(crate) keep_stale_markers: bool,
}

#[derive(Deserialize)]
pub struct QueryParams {
    token: Option<String>,
}

impl MetricsService {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        kafka_sink: KafkaSink,
        authorizer: Authorizer,
        max_request_body_size_bytes: usize,
        max_expanded_request_bytes: usize,
        remote_write_max_expanded_bytes: u64,
        series_label_gate: Arc<SeriesLabelGate>,
        label_cardinality: Arc<LabelCardinality>,
        k8s_resource_attributes: Arc<K8sResourceAttributes>,
        keep_stale_markers: bool,
    ) -> Self {
        Self {
            sink: kafka_sink,
            authorizer,
            max_request_body_size_bytes,
            max_expanded_request_bytes,
            remote_write_max_expanded_bytes,
            series_label_gate,
            label_cardinality,
            k8s_resource_attributes,
            keep_stale_markers,
        }
    }
}

pub(crate) fn decode_body_if_gzip_magic(
    body: Bytes,
    max_request_body_size_bytes: usize,
) -> Result<Bytes, (StatusCode, Json<serde_json::Value>)> {
    if !has_gzip_magic_header(&body) {
        return Ok(body);
    }

    match decompress_gzip_capped(&body, max_request_body_size_bytes) {
        Ok(decompressed) => Ok(Bytes::from(decompressed)),
        Err(CompressionError::OutputTooLarge {
            decompressed,
            limit,
        }) => Err((
            StatusCode::PAYLOAD_TOO_LARGE,
            Json(json!({
                "error": format!("Decompressed request body exceeds limit ({decompressed} > {limit} bytes)")
            })),
        )),
        Err(e) => Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"error": format!("Failed to decompress gzip request body: {e}")})),
        )),
    }
}

#[instrument(skip_all, fields(
    token = tracing::field::Empty,
    content_type = %headers.get("content-type")
        .and_then(|v| v.to_str().ok())
        .unwrap_or(""),
    user_agent = %headers.get("user-agent")
        .and_then(|v| v.to_str().ok())
        .unwrap_or(""),
    content_length = %headers.get("content-length")
        .and_then(|v| v.to_str().ok())
        .unwrap_or(""),
    content_encoding = %headers.get("content-encoding")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")))
]
pub async fn export_metrics_http(
    State(service): State<MetricsService>,
    Query(query_params): Query<QueryParams>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<Response, (StatusCode, Json<serde_json::Value>)> {
    let token =
        service
            .authorizer
            .authorize(&headers, query_params.token.as_deref(), Signal::Metrics)?;

    tracing::Span::current().record("token", token);

    let body = decode_body_if_gzip_magic(body, service.max_request_body_size_bytes)?;

    let export_request = match ExportMetricsServiceRequest::decode(body.as_ref()) {
        Ok(request) => request,
        Err(proto_err) => match parse_otel_metrics_message(&body) {
            Ok(request) => request,
            Err(json_err) => {
                if let Err(e) =
                    File::create("/tmp/last_failed_metric_event.txt").and_then(|mut file| {
                        file.write_all(token.as_bytes())
                            .and_then(|_| file.write_all(&body))
                    })
                {
                    error!("Failed to write last failed metric event to file: {}", e);
                }
                error!(
                    "Failed to decode JSON: {} or Protobuf: {}",
                    json_err, proto_err
                );
                return Err((
                    StatusCode::BAD_REQUEST,
                    Json(
                        json!({"error": format!("Failed to decode JSON: {} or Protobuf: {}", json_err, proto_err)}),
                    ),
                ));
            }
        },
    };

    check_metrics_expansion(&export_request, service.max_expanded_request_bytes)?;

    let mut rows: Vec<KafkaMetricRow> = Vec::new();
    let mut timestamps_overridden: u64 = 0;

    for resource_metrics in &export_request.resource_metrics {
        let resource_attributes = extract_resource_attributes(resource_metrics.resource.as_ref());
        for scope_metrics in &resource_metrics.scope_metrics {
            let instrumentation_scope = instrumentation_scope_name(scope_metrics.scope.as_ref());
            for metric in &scope_metrics.metrics {
                let (metric_rows, overridden) = match flatten_metric_converted(
                    metric.clone(),
                    &resource_attributes,
                    &instrumentation_scope,
                ) {
                    Ok(result) => result,
                    Err(e) => {
                        error!("Failed to flatten metric: {e}");
                        return Err((
                            StatusCode::BAD_REQUEST,
                            Json(json!({"error": "Bad input format provided"})),
                        ));
                    }
                };
                timestamps_overridden += overridden;
                rows.extend(metric_rows);
            }
        }
    }

    let source = Source::otlp();
    let detector = &service.label_cardinality;
    let records_bytes = sum_kafka_metric_row_bytes(&rows);
    let gate = &service.series_label_gate;
    let labelled = gate.classify(token, &rows);
    // A full cache reports uncached series as new on every row, so they count as repeats.
    let new_rows = if gate.cache_full(token) {
        &[]
    } else {
        labelled.new_series_rows()
    };
    detector.observe(token, &rows, new_rows, &source);
    detector.note_new_series(token, &rows, new_rows, &source);
    gate.strip_repeats(&mut rows, &labelled);

    let row_count = rows.len();
    let flags = if rows.is_empty() {
        None
    } else {
        detector.take_flags(token)
    };
    if let Err(e) = service
        .sink
        .write_metrics(
            token,
            rows,
            body.len() as u64,
            Some(records_bytes),
            timestamps_overridden,
            flags.as_ref().map(|flags| flags.header()),
        )
        .await
    {
        if let Some(flags) = flags {
            detector.restore_flags(flags);
        }
        error!("Failed to send metrics to Kafka: {}", e);
        return Err((
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": "Internal server error"})),
        ));
    } else {
        service.series_label_gate.commit(token, labelled);
        debug!(
            "Successfully sent {} metric data points to Kafka",
            row_count
        );
    }

    Ok(export_success_response(&headers))
}
