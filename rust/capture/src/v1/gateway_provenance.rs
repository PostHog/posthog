// AI-gateway provenance verification.
//
// The gateway bills a customer's LLM calls against a prepaid wallet and posts an
// `$ai_generation` per call through capture, so those events must be excluded from
// the team's billable AIO usage. The `$ai_gateway*` properties are client-settable
// and untrusted, so the gateway HMAC-signs each event and capture verifies here,
// before the llm_events limiter: a valid, fresh signature exempts the event.
// The v1 endpoints publish the result as Kafka `options`, and ingestion stamps the
// trusted `$ai_gateway_verified` or strips the whole `$ai_gateway*` namespace from it.
// The legacy `/i/v0/ai` endpoint stamps or strips the properties itself with
// `stamp_verified` and `strip_gateway`.

use axum::http::HeaderMap;
use chrono::{DateTime, Utc};
use serde_json::{Map, Value};

use crate::gateway_provenance as shared;

pub use crate::gateway_provenance::Provenance;
pub use crate::gateway_provenance::VERIFIED_PROPERTY;

use super::constants::{
    POSTHOG_AI_GATEWAY_REQUEST_ID, POSTHOG_AI_GATEWAY_SIGNATURE, POSTHOG_AI_GATEWAY_SIGNED_AT,
};

/// Stamped from the signed header (not the client value) so billing can dedup
/// exemptions by it.
const REQUEST_ID_PROPERTY: &str = "$ai_gateway_request_id";

/// Counter on each provenance decision, labelled by `reason` so forgery and clock skew
/// are alertable. The v1 endpoints count `verified` and `stale`; the legacy AI endpoint
/// also counts `forged` and `stripped`.
pub const PROVENANCE_METRIC: &str = "capture_v1_gateway_provenance";

/// How far `signed_at` may sit from capture's receive time. Capture stamps the
/// event (no ingestion lag), so the window only absorbs gateway/capture clock skew.
pub use shared::FRESHNESS_WINDOW_SECS;

/// The provenance signature carried on the request headers.
#[derive(Debug, Clone)]
pub struct GatewaySignature {
    pub signature: String,
    pub signed_at: String,
    pub request_id: String,
}

/// Reads the provenance headers. `None` unless both signature and signed_at are
/// present; `request_id` defaults to empty when absent (untrusted downstream).
pub fn parse_signature(headers: &HeaderMap) -> Option<GatewaySignature> {
    Some(GatewaySignature {
        signature: shared::header_str(headers, POSTHOG_AI_GATEWAY_SIGNATURE)?,
        signed_at: shared::header_str(headers, POSTHOG_AI_GATEWAY_SIGNED_AT)?,
        request_id: shared::header_str(headers, POSTHOG_AI_GATEWAY_REQUEST_ID).unwrap_or_default(),
    })
}

/// Verifies the HMAC over the gateway's canonical tuple, then checks freshness.
pub fn verify(
    secret: &[u8],
    token: &str,
    distinct_id: &str,
    sig: &GatewaySignature,
    now: DateTime<Utc>,
) -> Provenance {
    let message = shared::canonical(&[token, distinct_id, &sig.request_id, &sig.signed_at]);
    shared::verify(secret, &message, &sig.signature, &sig.signed_at, now)
}

/// Stamps the trusted marker and the signed request_id, overwriting client values.
/// Other `$ai_gateway*` props rode a valid signature, so they survive.
pub fn stamp_verified(props: &mut Map<String, Value>, request_id: &str) {
    props.insert(VERIFIED_PROPERTY.to_string(), Value::Bool(true));
    props.insert(
        REQUEST_ID_PROPERTY.to_string(),
        Value::String(request_id.to_owned()),
    );
}

/// Removes the whole `$ai_gateway*` namespace so a forged marker can't reach billing.
pub fn strip_gateway(props: &mut Map<String, Value>) {
    props.retain(|k, _| !k.starts_with(shared::GATEWAY_PREFIX));
}

/// Test-only signer: produces the hex HMAC the gateway would emit for this tuple,
/// so other modules' (and integration) tests can build signatures `verify` accepts.
#[cfg(any(test, feature = "test-utils"))]
pub fn sign_for_test(
    secret: &[u8],
    token: &str,
    distinct_id: &str,
    request_id: &str,
    signed_at: &str,
) -> String {
    shared::sign(secret, &[token, distinct_id, request_id, signed_at])
}

#[cfg(test)]
mod tests {
    use super::*;

    const SECRET: &[u8] = b"test-signing-secret";
    const TOKEN: &str = "phc_test";
    const DISTINCT_ID: &str = "user-7";

    fn sign(token: &str, distinct_id: &str, request_id: &str, signed_at: &str) -> String {
        sign_for_test(SECRET, token, distinct_id, request_id, signed_at)
    }

    fn now() -> DateTime<Utc> {
        "2026-05-28T10:00:00Z".parse().unwrap()
    }

    fn valid_sig(request_id: &str) -> GatewaySignature {
        let signed_at = "2026-05-28T10:00:00Z".to_string();
        GatewaySignature {
            signature: sign(TOKEN, DISTINCT_ID, request_id, &signed_at),
            signed_at,
            request_id: request_id.to_string(),
        }
    }

    #[test]
    fn verifies_a_valid_fresh_signature() {
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &valid_sig("req-1"), now()),
            Provenance::Verified
        );
    }

    #[test]
    fn verifies_with_an_empty_request_id() {
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &valid_sig(""), now()),
            Provenance::Verified
        );
    }

    #[test]
    fn rejects_a_tampered_distinct_id() {
        assert_eq!(
            verify(SECRET, TOKEN, "user-8", &valid_sig("req-1"), now()),
            Provenance::Invalid
        );
    }

    #[test]
    fn rejects_a_tampered_token() {
        assert_eq!(
            verify(SECRET, "phc_other", DISTINCT_ID, &valid_sig("req-1"), now()),
            Provenance::Invalid
        );
    }

    #[test]
    fn rejects_a_garbage_signature() {
        let mut sig = valid_sig("req-1");
        sig.signature = "deadbeef".to_string();
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &sig, now()),
            Provenance::Invalid
        );
    }

    #[test]
    fn rejects_a_non_hex_signature() {
        let mut sig = valid_sig("req-1");
        sig.signature = "not-hex".to_string();
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &sig, now()),
            Provenance::Invalid
        );
    }

    #[test]
    fn rejects_a_wrong_secret() {
        let signed_at = "2026-05-28T10:00:00Z".to_string();
        let sig = GatewaySignature {
            signature: shared::sign(b"other-secret", &[TOKEN, DISTINCT_ID, "req-1", &signed_at]),
            signed_at,
            request_id: "req-1".to_string(),
        };
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &sig, now()),
            Provenance::Invalid
        );
    }

    #[test]
    fn distinct_id_cannot_shift_field_boundaries() {
        // A signature for (distinct_id="user", request_id="req") must NOT verify
        // when the boundary-shifting candidate (distinct_id="user\nreq",
        // request_id="") is presented. A delimiter join would collide here;
        // length-prefixing keeps the two encodings distinct.
        let signed_at = "2026-05-28T10:00:00Z".to_string();
        let signature = sign(TOKEN, "user", "req", &signed_at);
        let forged = GatewaySignature {
            signature,
            signed_at,
            request_id: String::new(),
        };
        assert_eq!(
            verify(SECRET, TOKEN, "user\nreq", &forged, now()),
            Provenance::Invalid
        );
    }

    #[test]
    fn rejects_a_stale_signature() {
        let stale = (now() - chrono::Duration::seconds(FRESHNESS_WINDOW_SECS + 1)).to_rfc3339();
        let sig = GatewaySignature {
            signature: sign(TOKEN, DISTINCT_ID, "req-1", &stale),
            signed_at: stale,
            request_id: "req-1".to_string(),
        };
        // Valid HMAC, but outside the window — clock skew, not forgery.
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &sig, now()),
            Provenance::Stale
        );
    }

    #[test]
    fn accepts_a_signature_at_the_window_edge() {
        let edge = (now() - chrono::Duration::seconds(FRESHNESS_WINDOW_SECS)).to_rfc3339();
        let sig = GatewaySignature {
            signature: sign(TOKEN, DISTINCT_ID, "req-1", &edge),
            signed_at: edge,
            request_id: "req-1".to_string(),
        };
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &sig, now()),
            Provenance::Verified
        );
    }

    #[test]
    fn accepts_a_future_signature_at_the_window_edge() {
        // Freshness is symmetric: a signed_at exactly +window in the future is
        // accepted, mirroring the past edge. Guards the `.abs()` on the skew.
        let edge = (now() + chrono::Duration::seconds(FRESHNESS_WINDOW_SECS)).to_rfc3339();
        let sig = GatewaySignature {
            signature: sign(TOKEN, DISTINCT_ID, "req-1", &edge),
            signed_at: edge,
            request_id: "req-1".to_string(),
        };
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &sig, now()),
            Provenance::Verified
        );
    }

    #[test]
    fn rejects_a_future_signature_past_the_window() {
        // One second past the future edge is rejected.
        let beyond = (now() + chrono::Duration::seconds(FRESHNESS_WINDOW_SECS + 1)).to_rfc3339();
        let sig = GatewaySignature {
            signature: sign(TOKEN, DISTINCT_ID, "req-1", &beyond),
            signed_at: beyond,
            request_id: "req-1".to_string(),
        };
        // Valid HMAC, but past the future edge — skew, not forgery.
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &sig, now()),
            Provenance::Stale
        );
    }

    #[test]
    fn rejects_an_unparseable_signed_at() {
        let sig = GatewaySignature {
            signature: sign(TOKEN, DISTINCT_ID, "req-1", "not-a-date"),
            signed_at: "not-a-date".to_string(),
            request_id: "req-1".to_string(),
        };
        // HMAC is valid (the gateway signed it), but the timestamp doesn't
        // parse, so freshness fails — never trusted.
        assert_eq!(
            verify(SECRET, TOKEN, DISTINCT_ID, &sig, now()),
            Provenance::Stale
        );
    }

    #[test]
    fn parse_requires_signature_and_signed_at() {
        let mut headers = HeaderMap::new();
        assert!(parse_signature(&headers).is_none());
        headers.insert(POSTHOG_AI_GATEWAY_SIGNATURE, "abc".parse().unwrap());
        assert!(parse_signature(&headers).is_none());
        headers.insert(
            POSTHOG_AI_GATEWAY_SIGNED_AT,
            "2026-05-28T10:00:00Z".parse().unwrap(),
        );
        let sig = parse_signature(&headers).unwrap();
        assert_eq!(sig.signature, "abc");
        assert_eq!(sig.request_id, "");
    }

    #[test]
    fn stamp_verified_overwrites_a_client_value_and_keeps_other_props() {
        let mut props: Map<String, Value> = serde_json::from_str(
            r#"{"$ai_gateway": true, "$ai_gateway_verified": false, "$ai_gateway_request_id": "client-fake", "$ai_model": "claude"}"#,
        )
        .unwrap();
        stamp_verified(&mut props, "signed-req");
        assert_eq!(props["$ai_gateway_verified"], Value::Bool(true));
        // request_id is overwritten with the signed value, not the client's.
        assert_eq!(
            props["$ai_gateway_request_id"],
            Value::String("signed-req".to_string())
        );
        assert_eq!(props["$ai_gateway"], Value::Bool(true));
        assert_eq!(props["$ai_model"], Value::String("claude".to_string()));
    }

    #[test]
    fn strip_gateway_removes_the_whole_namespace_including_a_forged_marker() {
        let mut props: Map<String, Value> = serde_json::from_str(
            r#"{"$ai_gateway": true, "$ai_gateway_verified": true, "$ai_model": "claude"}"#,
        )
        .unwrap();
        strip_gateway(&mut props);
        assert!(!props.contains_key("$ai_gateway"));
        assert!(!props.contains_key("$ai_gateway_verified"));
        assert_eq!(props["$ai_model"], Value::String("claude".to_string()));
    }

    #[test]
    fn accepts_the_cross_language_known_answer() {
        // The exact hex the Go signer produces for this input (ai-gateway
        // internal/emitter/signer_test.go TestSigner_KnownAnswer). If either
        // side's length-prefixed canonical form drifts, this fails and real
        // gateway signatures stop verifying.
        let sig = GatewaySignature {
            signature: "a3de0bf6819919c28f6bf6e8b61f01d53d4f313bd57a67e4a31d3f4fc1161351"
                .to_string(),
            signed_at: "2026-05-28T10:00:00Z".to_string(),
            request_id: "req-123".to_string(),
        };
        let now: DateTime<Utc> = "2026-05-28T10:00:00Z".parse().unwrap();
        assert_eq!(
            verify(b"test-signing-secret", "phc_test", "user-7", &sig, now),
            Provenance::Verified
        );
    }
}
