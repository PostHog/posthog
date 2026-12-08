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

/// The longest hard cap of any action: the router's default largest budget.
pub fn max_action_timeout() -> Duration {
    ACTIONS
        .iter()
        .map(ActionSpec::max_timeout)
        .max()
        .unwrap_or_default()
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

/// Why the router refuses a request body before routing it. Both are the
/// `bad_request` of the contract, which the router answers with
/// `INVALID_ARGUMENT`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum BodyError {
    /// The body is not a JSON object with an integer `contract_version`: the
    /// contract's `MalformedPayload`.
    Malformed,
    /// The version is an integer outside [`MIN_CONTRACT_VERSION`,
    /// `CONTRACT_VERSION`]: the contract's `UnsupportedContractVersion`.
    UnsupportedVersion(String),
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

/// Check the `contract_version` of a request body, as the contract's decoder
/// does in strict mode: the field is required and must be a JSON integer, so
/// the router never defaults it. A string, a float such as `1.0`, a boolean or
/// `null` is malformed. The router reads only this field; the worker checks
/// the rest of the body.
pub fn check_version(body: &[u8]) -> Result<(), BodyError> {
    let value: serde_json::Value =
        serde_json::from_slice(body).map_err(|_| BodyError::Malformed)?;
    let Some(serde_json::Value::Number(version)) = value.get("contract_version") else {
        return Err(BodyError::Malformed);
    };
    let in_window =
        |v: i64| (i64::from(MIN_CONTRACT_VERSION)..=i64::from(CONTRACT_VERSION)).contains(&v);
    match (version.as_i64(), version.as_u64()) {
        (Some(v), _) if in_window(v) => Ok(()),
        (Some(_), _) | (None, Some(_)) => Err(BodyError::UnsupportedVersion(version.to_string())),
        // A float. An integer above u64 also parses as one, and the contract
        // calls it unsupported rather than malformed; both are `bad_request`.
        (None, None) => Err(BodyError::Malformed),
    }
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

    /// The same inputs as `codec._head` of the contract, with the error
    /// it raises: `UnsupportedContractVersion` or `MalformedPayload`.
    #[test]
    fn test_check_version_matches_the_contract_decoder() {
        let unsupported = |v: &str| Err(BodyError::UnsupportedVersion(v.to_string()));
        let cases: [(&str, Result<(), BodyError>); 14] = [
            (r#"{"contract_version":1}"#, Ok(())),
            (
                r#"{"contract_version":1,"action":"cdc.get_status","x":[]}"#,
                Ok(()),
            ),
            (r#"{"contract_version":0}"#, unsupported("0")),
            (r#"{"contract_version":2}"#, unsupported("2")),
            (r#"{"contract_version":-1}"#, unsupported("-1")),
            (
                r#"{"contract_version":18446744073709551615}"#,
                unsupported("18446744073709551615"),
            ),
            // A missing version is malformed: the contract never defaults it.
            (r#"{"action":"cdc.get_status"}"#, Err(BodyError::Malformed)),
            (r#"{"contract_version":"1"}"#, Err(BodyError::Malformed)),
            (r#"{"contract_version":1.0}"#, Err(BodyError::Malformed)),
            (r#"{"contract_version":1.5}"#, Err(BodyError::Malformed)),
            (r#"{"contract_version":true}"#, Err(BodyError::Malformed)),
            (r#"{"contract_version":null}"#, Err(BodyError::Malformed)),
            ("[1]", Err(BodyError::Malformed)),
            ("not json", Err(BodyError::Malformed)),
        ];
        assert_eq!(
            (MIN_CONTRACT_VERSION, CONTRACT_VERSION),
            (1, 1),
            "update the cases"
        );
        for (body, expected) in cases {
            assert_eq!(check_version(body.as_bytes()), expected, "{body}");
        }
    }
}
