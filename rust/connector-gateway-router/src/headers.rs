//! The metadata the router passes to a worker. Only the keys on
//! [`FORWARDED_HEADERS`] pass; the router sets the deadline itself.

use std::time::Duration;

use tonic::metadata::{MetadataMap, MetadataValue};

use crate::deadline::DEADLINE_HEADER;

pub const AUTHORIZATION: &str = "authorization";
pub const ACTION: &str = "x-connector-action";
pub const IDEMPOTENT: &str = "x-connector-idempotent";
pub const REQUEST_ID: &str = "x-request-id";

/// Caller headers the worker receives unchanged.
pub const FORWARDED_HEADERS: [&str; 4] = [AUTHORIZATION, ACTION, IDEMPOTENT, REQUEST_ID];

/// The metadata of the outgoing call: the allowlisted caller headers, and the
/// time left before the deadline in [`DEADLINE_HEADER`].
pub fn outgoing_metadata(incoming: &MetadataMap, remaining: Duration) -> MetadataMap {
    let mut out = MetadataMap::new();
    for key in FORWARDED_HEADERS {
        for value in incoming.get_all(key) {
            out.append(key, value.clone());
        }
    }
    let millis = u64::try_from(remaining.as_millis()).unwrap_or(u64::MAX);
    out.insert(DEADLINE_HEADER, MetadataValue::from(millis));
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_outgoing_metadata_keeps_only_the_allowlist() {
        let mut incoming = MetadataMap::new();
        incoming.insert(AUTHORIZATION, "Bearer token".parse().unwrap());
        incoming.insert(ACTION, "source.discover_schemas".parse().unwrap());
        incoming.insert(IDEMPOTENT, "true".parse().unwrap());
        incoming.insert(REQUEST_ID, "req-1".parse().unwrap());
        incoming.insert("x-client-name", "web".parse().unwrap());
        incoming.insert("cookie", "session=1".parse().unwrap());
        incoming.insert(DEADLINE_HEADER, "999999".parse().unwrap());
        incoming.insert_bin("trace-bin", MetadataValue::from_bytes(b"x"));

        let out = outgoing_metadata(&incoming, Duration::from_millis(1234));

        let mut keys: Vec<String> = out
            .keys()
            .map(|k| match k {
                tonic::metadata::KeyRef::Ascii(k) => k.as_str().to_string(),
                tonic::metadata::KeyRef::Binary(k) => k.as_str().to_string(),
            })
            .collect();
        keys.sort();
        assert_eq!(
            keys,
            vec![
                "authorization",
                "x-connector-action",
                "x-connector-deadline-ms",
                "x-connector-idempotent",
                "x-request-id",
            ]
        );
        assert_eq!(out.get(DEADLINE_HEADER).unwrap(), "1234");
        assert_eq!(out.get(AUTHORIZATION).unwrap(), "Bearer token");
    }
}
