//! The router's checks against the connector gateway contract.
//!
//! [`contract_table`] is generated from `ACTIONS` in
//! `products/warehouse_sources/backend/connector_gateway/contract/table.py`,
//! so every action name, retry policy, timeout, size limit and header name
//! comes from there.

use std::time::Duration;

use tonic::metadata::MetadataMap;

pub use crate::contract_table::{
    action_spec, ActionSpec, ACTIONS, CONTRACT_VERSION, HEADER_ACTION, HEADER_AUTHORIZATION,
    HEADER_DEADLINE_MS, HEADER_IDEMPOTENT, HEADER_REQUEST_ID, MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES, MIN_CONTRACT_VERSION,
};

/// The Flight action that a token must name to authorize `ListActions`.
/// Django mints no such token today, so production callers cannot list
/// actions.
pub const LIST_ACTIONS_SCOPE: &str = "flight.list_actions";

impl ActionSpec {
    /// The budget when the caller sends none.
    pub fn default_timeout(&self) -> Duration {
        Duration::from_millis(self.default_timeout_ms)
    }

    /// The largest budget the worker accepts for this action.
    pub fn max_timeout(&self) -> Duration {
        Duration::from_millis(self.max_timeout_ms)
    }
}

/// Whether one call of `spec` may run twice. The contract decides, and
/// `x-connector-idempotent: false` can lower it for one call. The header is
/// not signed, so it can never raise it.
pub fn is_idempotent(spec: &ActionSpec, metadata: &MetadataMap) -> bool {
    let lowered = metadata
        .get(HEADER_IDEMPOTENT)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.trim().eq_ignore_ascii_case("false"));
    spec.idempotent && !lowered
}

/// Why the router refuses a request body before routing it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum BodyError {
    /// The body is not a JSON object with an integer `contract_version`.
    Malformed,
    /// The version is outside [`MIN_CONTRACT_VERSION`, `CONTRACT_VERSION`].
    UnsupportedVersion(i64),
}

impl BodyError {
    pub fn message(&self) -> String {
        match self {
            BodyError::Malformed => {
                "the request body is not a contract request with a contract_version".to_string()
            }
            BodyError::UnsupportedVersion(v) => format!(
                "contract version {v} is not supported; this router accepts \
                 {MIN_CONTRACT_VERSION} to {CONTRACT_VERSION}"
            ),
        }
    }
}

/// Check the `contract_version` of a request body. The router reads only that
/// field; the worker checks the rest of the body.
pub fn check_version(body: &[u8]) -> Result<(), BodyError> {
    let value: serde_json::Value =
        serde_json::from_slice(body).map_err(|_| BodyError::Malformed)?;
    let version = value
        .get("contract_version")
        .and_then(serde_json::Value::as_i64)
        .ok_or(BodyError::Malformed)?;
    if version < i64::from(MIN_CONTRACT_VERSION) || version > i64::from(CONTRACT_VERSION) {
        return Err(BodyError::UnsupportedVersion(version));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_header_can_only_lower_idempotency() {
        let read = action_spec("source.discover_schemas").unwrap();
        let write = action_spec("webhook.create").unwrap();
        assert!(read.idempotent && !write.idempotent);
        // (header value, idempotent for the read, idempotent for the write)
        let cases = [
            (None, true, false),
            (Some("true"), true, false),
            (Some("TRUE"), true, false),
            (Some("false"), false, false),
            (Some(" False "), false, false),
            (Some("yes"), true, false),
        ];
        for (header, for_read, for_write) in cases {
            let mut metadata = MetadataMap::new();
            if let Some(value) = header {
                metadata.insert(HEADER_IDEMPOTENT, value.parse().unwrap());
            }
            assert_eq!(is_idempotent(read, &metadata), for_read, "{header:?}");
            assert_eq!(is_idempotent(write, &metadata), for_write, "{header:?}");
        }
    }

    #[test]
    fn test_unknown_actions_have_no_spec() {
        for name in ["source.a_future_action", "", "health", LIST_ACTIONS_SCOPE] {
            assert!(action_spec(name).is_none(), "{name}");
        }
        for spec in &ACTIONS {
            assert_eq!(action_spec(spec.name), Some(spec));
            assert!(
                spec.default_timeout() <= spec.max_timeout(),
                "{}",
                spec.name
            );
        }
    }

    #[test]
    fn test_check_version() {
        let body = |v: &str| format!(r#"{{"contract_version":{v},"action":"cdc.get_status"}}"#);
        assert_eq!(
            check_version(body(&CONTRACT_VERSION.to_string()).as_bytes()),
            Ok(())
        );
        assert_eq!(
            check_version(body(&MIN_CONTRACT_VERSION.to_string()).as_bytes()),
            Ok(())
        );
        let too_new = i64::from(CONTRACT_VERSION) + 1;
        let too_old = i64::from(MIN_CONTRACT_VERSION) - 1;
        let cases: [(Vec<u8>, BodyError); 7] = [
            (
                body(&too_new.to_string()).into_bytes(),
                BodyError::UnsupportedVersion(too_new),
            ),
            (
                body(&too_old.to_string()).into_bytes(),
                BodyError::UnsupportedVersion(too_old),
            ),
            (body("\"1\"").into_bytes(), BodyError::Malformed),
            (body("1.5").into_bytes(), BodyError::Malformed),
            (b"{}".to_vec(), BodyError::Malformed),
            (b"[1]".to_vec(), BodyError::Malformed),
            (b"not json".to_vec(), BodyError::Malformed),
        ];
        for (body, expected) in cases {
            assert_eq!(
                check_version(&body),
                Err(expected),
                "{}",
                String::from_utf8_lossy(&body)
            );
        }
    }
}
