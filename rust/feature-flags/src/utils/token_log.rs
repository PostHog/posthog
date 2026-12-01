use std::borrow::Cow;

const SECRET_KEY_PREFIXES: [&str; 7] = ["phx_", "phs_", "pha_", "phr_", "phh_", "phe_", "phvt_"];

/// Redacts a token for safe logging, showing only a prefix and suffix.
pub fn redact_token(token: &str) -> String {
    match (token.get(..4), token.get(token.len().saturating_sub(4)..)) {
        (Some(prefix), Some(suffix)) if token.len() > 8 => format!("{prefix}…{suffix}"),
        _ => "***".to_string(),
    }
}

/// Keeps `phc_` project tokens whole, because they are public and identify the project in logs.
/// Any other value in a token field can be a private key, so only its prefix and suffix are logged.
pub fn loggable_token(token: &str) -> Cow<'_, str> {
    if token.starts_with("phc_") {
        Cow::Borrowed(token)
    } else {
        Cow::Owned(redact_token(token))
    }
}

/// Some clients send a PostHog secret key as the distinct ID. Logs keep only the key prefix,
/// which shows the kind of key the client sent, and drop the secret part.
pub fn loggable_distinct_id(distinct_id: &str) -> Cow<'_, str> {
    match SECRET_KEY_PREFIXES
        .iter()
        .find(|prefix| distinct_id.starts_with(*prefix))
    {
        Some(prefix) => Cow::Owned(format!("{prefix}<redacted>")),
        None => Cow::Borrowed(distinct_id),
    }
}

pub fn loggable_distinct_ids(distinct_ids: &[String]) -> Vec<Cow<'_, str>> {
    distinct_ids
        .iter()
        .map(|distinct_id| loggable_distinct_id(distinct_id))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use rstest::rstest;

    #[test]
    fn test_redact_token() {
        assert_eq!(redact_token("short"), "***");
        assert_eq!(redact_token("phc_abcdefghijklmnop"), "phc_…mnop");
        assert_eq!(redact_token("12345678"), "***");
        assert_eq!(redact_token("123456789"), "1234…6789");
    }

    #[test]
    fn test_loggable_token() {
        assert_eq!(
            loggable_token("phc_abcdefghijklmnop"),
            "phc_abcdefghijklmnop"
        );
        assert_eq!(loggable_token("phx_abcdefghijklmnop"), "phx_…mnop");
        assert_eq!(loggable_token("legacy-token-value"), "lega…alue");
        assert_eq!(loggable_token("short"), "***");
    }

    #[rstest]
    #[case("phx_abcdefghijklmnop", "phx_<redacted>")]
    #[case("phs_abcdefghijklmnop", "phs_<redacted>")]
    #[case("phvt_abcdefghijklmnop", "phvt_<redacted>")]
    #[case("phc_abcdefghijklmnop", "phc_abcdefghijklmnop")]
    #[case("user_phx_123", "user_phx_123")]
    fn test_loggable_distinct_id(#[case] distinct_id: &str, #[case] logged: &str) {
        assert_eq!(loggable_distinct_id(distinct_id), logged);
    }
}
