//! HTTP-level integration tests for the v1 analytics pipeline.
//!
//! These tests verify the full server path:
//!   POST /i/v1/analytics/events -> router -> handler -> process_batch
//!     -> outputs -> real Kafka -> consumer -> CapturedEvent
//!
//! Requires Docker Kafka (same rig as the other integration tests).
//!
//! Scope is deliberately narrow: the HTTP->Kafka round trip for a single event
//! and a small batch. `v1_publish.rs` covers payload shape, header parity,
//! partition keys and destination routing at the outputs layer.

#[path = "common/utils.rs"]
mod utils;
use utils::*;

use anyhow::Result;
use common_types::CapturedEvent;
use uuid::Uuid;

use capture::v1::analytics::types::Event;
use capture::v1::gateway_provenance::sign_for_test;
use capture::v1::test_utils::{batch_payload, raw_obj, valid_event};

const TOKEN: &str = "phc_http_integration_token";
const GW_SECRET: &str = "test-signing-secret";

/// A fresh `$pageview` event with a unique UUID and the given distinct_id.
fn pageview(distinct_id: &str) -> Event {
    let mut e = valid_event();
    e.uuid = Uuid::new_v4().to_string();
    e.distinct_id = distinct_id.to_string();
    e
}

fn named(distinct_id: &str, name: &str) -> Event {
    let mut e = pageview(distinct_id);
    e.event = name.to_string();
    e
}

async fn parse_body(res: reqwest::Response) -> serde_json::Value {
    let bytes = res.bytes().await.expect("failed to read response body");
    serde_json::from_slice(&bytes).expect("response body must be JSON")
}

// ---------------------------------------------------------------------------
// Single event: HTTP -> real Kafka round trip
// ---------------------------------------------------------------------------

#[tokio::test]
async fn v1_http_single_event_to_kafka() -> Result<()> {
    setup_tracing();
    let topic = EphemeralTopic::new().await;
    let server = ServerHandle::for_v1_topic(&topic).await;

    let ev = pageview("http-user-1");
    let uuid = ev.uuid.clone();
    let payload = batch_payload(std::slice::from_ref(&ev));

    let res = server.capture_v1(TOKEN, payload).await;
    assert_eq!(res.status(), reqwest::StatusCode::OK);

    let body = parse_body(res).await;
    assert_eq!(
        body["results"][uuid.as_str()]["result"],
        "ok",
        "event should be acked ok in the response body: {body}"
    );

    let captured: CapturedEvent = serde_json::from_value(topic.next_event()?)?;
    assert_eq!(captured.uuid.to_string(), uuid);
    assert_eq!(captured.distinct_id, "http-user-1");
    assert_eq!(captured.event, "$pageview");
    assert_eq!(captured.token, TOKEN);

    topic.assert_empty();
    Ok(())
}

// ---------------------------------------------------------------------------
// Small batch: HTTP -> real Kafka round trip
// ---------------------------------------------------------------------------

#[tokio::test]
async fn v1_http_batch_to_kafka() -> Result<()> {
    setup_tracing();
    let topic = EphemeralTopic::new().await;
    let server = ServerHandle::for_v1_topic(&topic).await;

    let events = vec![
        pageview("http-batch-0"),
        named("http-batch-1", "$identify"),
        named("http-batch-2", "button_clicked"),
    ];
    let uuids: Vec<String> = events.iter().map(|e| e.uuid.clone()).collect();
    let payload = batch_payload(&events);

    let res = server.capture_v1(TOKEN, payload).await;
    assert_eq!(res.status(), reqwest::StatusCode::OK);

    let body = parse_body(res).await;
    for uuid in &uuids {
        assert_eq!(
            body["results"][uuid.as_str()]["result"],
            "ok",
            "every event should be acked ok: {body}"
        );
    }

    let mut distinct_ids = Vec::new();
    for _ in 0..events.len() {
        let captured: CapturedEvent = serde_json::from_value(topic.next_event()?)?;
        assert_eq!(captured.token, TOKEN);
        distinct_ids.push(captured.distinct_id.clone());
    }
    distinct_ids.sort();
    assert_eq!(
        distinct_ids,
        vec!["http-batch-0", "http-batch-1", "http-batch-2"]
    );

    topic.assert_empty();
    Ok(())
}

// ---------------------------------------------------------------------------
// Gateway provenance: HTTP -> provenance options in Kafka, properties untouched
// ---------------------------------------------------------------------------

#[tokio::test]
async fn v1_http_gateway_provenance_ships_as_options_with_properties_untouched() -> Result<()> {
    setup_tracing();
    let topic = EphemeralTopic::new().await;
    let server = ServerHandle::for_v1_topic_with_signing_secret(&topic, GW_SECRET).await;

    let request_id = "gw-req-1";
    let signed_at = chrono::Utc::now().to_rfc3339();
    let signature = sign_for_test(
        GW_SECRET.as_bytes(),
        TOKEN,
        "gw-user-1",
        request_id,
        &signed_at,
    );
    let properties =
        r#"{"$ai_model":"claude","$ai_gateway_verified":true,"$ai_gateway_request_id":"client"}"#;
    // The request is signed for gw-user-1 only, so the other event is unverified.
    let mut signed = named("gw-user-1", "$ai_generation");
    signed.properties = raw_obj(properties);
    let mut forged = named("forged-user", "$ai_generation");
    forged.properties = raw_obj(properties);
    let payload = batch_payload(&[signed, forged]);

    let res = server
        .capture_v1_with_gateway_headers(TOKEN, payload, &signature, &signed_at, request_id)
        .await;
    assert_eq!(res.status(), reqwest::StatusCode::OK);

    let mut seen = Vec::new();
    for _ in 0..2 {
        let captured: CapturedEvent = serde_json::from_value(topic.next_event()?)?;
        let data: serde_json::Value = serde_json::from_str(&captured.data)?;
        assert_eq!(
            data["properties"],
            serde_json::from_str::<serde_json::Value>(properties)?,
            "capture must not touch the properties"
        );
        let options = captured
            .options
            .expect("an $ai_* event always carries options");
        seen.push((
            captured.distinct_id.clone(),
            options.get("ai_gateway_verified").cloned(),
            options.get("ai_gateway_request_id").cloned(),
        ));
    }
    seen.sort_by(|a, b| a.0.cmp(&b.0));
    assert_eq!(
        seen,
        vec![
            (
                "forged-user".to_string(),
                Some(serde_json::json!(false)),
                None
            ),
            (
                "gw-user-1".to_string(),
                Some(serde_json::json!(true)),
                Some(serde_json::json!("gw-req-1"))
            ),
        ]
    );

    topic.assert_empty();
    Ok(())
}

// ---------------------------------------------------------------------------
// Heatmap data: published unsplit, for Node ingestion to split
// ---------------------------------------------------------------------------

/// Legacy capture splits heatmap data into a `$$heatmap` event and marks the original with the
/// `skip_heatmap_processing` header. Capture v1 does neither: Node ingestion's analytics lane splits
/// any event without the header (`redirect-heatmap-data-step.ts`), so v1 must publish the event once,
/// with its properties untouched and no such header.
#[tokio::test]
async fn v1_http_heatmap_data_published_unsplit_without_skip_header() -> Result<()> {
    setup_tracing();
    let topic = EphemeralTopic::new().await;
    // Every output, the heatmaps topic included, points at this topic, so a split would show here.
    let server = ServerHandle::for_v1_topic(&topic).await;

    let properties = r#"{"$current_url":"https://example.com/b","$prev_pageview_pathname":"/a","$prev_pageview_max_scroll":1200,"$viewport_height":800,"$viewport_width":1280,"$heatmap_data":{"https://example.com/b":[{"x":10,"y":20,"target_fixed":false,"type":"click"}]}}"#;
    let mut ev = pageview("heatmap-user");
    ev.properties = raw_obj(properties);
    let payload = batch_payload(std::slice::from_ref(&ev));

    let res = server.capture_v1(TOKEN, payload).await;
    assert_eq!(res.status(), reqwest::StatusCode::OK);

    let (event_json, headers) = topic.next_message_with_headers()?;
    let captured: CapturedEvent = serde_json::from_value(event_json)?;
    assert_eq!(captured.event, "$pageview");
    let data: serde_json::Value = serde_json::from_str(&captured.data)?;
    assert_eq!(
        data["properties"],
        serde_json::from_str::<serde_json::Value>(properties)?,
        "capture must not touch the properties"
    );
    assert!(
        !headers.contains_key("skip_heatmap_processing"),
        "the header tells Node ingestion the event is already split: {headers:?}"
    );

    topic.assert_empty();
    Ok(())
}
