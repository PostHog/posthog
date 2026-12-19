//! The ingestion lane that sent a `/process` request. Node sets the header from its
//! `INGESTION_OVERFLOW_MODE`.

use axum::http::HeaderMap;

pub const LANE_HEADER: &str = "x-cymbal-overflow-mode";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Lane {
    Main,
    Overflow,
}

impl Lane {
    /// A request with no known lane is never shed and never waits, so a caller that does not send
    /// the header keeps the uncapped behaviour. A caller that cannot take per-item results gets no
    /// lane, because a `retry` for one event would fail its whole request.
    pub fn from_request(headers: &HeaderMap, item_results: bool) -> Option<Self> {
        if !item_results {
            return None;
        }
        match headers.get(LANE_HEADER)?.to_str().ok()?.trim() {
            "redirect" => Some(Self::Main),
            "consume" => Some(Self::Overflow),
            _ => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use axum::http::HeaderValue;

    use super::*;

    #[test]
    fn only_a_known_header_with_item_results_names_a_lane() {
        let with = |value: &str| {
            let mut headers = HeaderMap::new();
            headers.insert(LANE_HEADER, HeaderValue::from_str(value).unwrap());
            headers
        };

        assert_eq!(
            Lane::from_request(&with("redirect"), true),
            Some(Lane::Main)
        );
        assert_eq!(
            Lane::from_request(&with("consume"), true),
            Some(Lane::Overflow)
        );
        for (headers, item_results) in [
            (with("redirect"), false),
            (with("disabled"), true),
            (HeaderMap::new(), true),
        ] {
            assert_eq!(Lane::from_request(&headers, item_results), None);
        }
    }
}
