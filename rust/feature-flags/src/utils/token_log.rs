use regex::{Captures, Regex};
use std::borrow::Cow;
use std::sync::LazyLock;

// `\b` treats `_` as a word character, so IDs such as `user_phx_1` and `graphs_user` do not match.
static SECRET_KEY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b(phx_|phs_|pha_|phr_|phh_|phe_|phvt_)([A-Za-z0-9_-]*)")
        .expect("secret key pattern is valid")
});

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

/// Keeps the prefix and last 4 characters of each secret key in a logged value, so a leaked key can be found and revoked.
pub fn redact_secret_keys(value: &str) -> Cow<'_, str> {
    SECRET_KEY.replace_all(value, |caps: &Captures| {
        let rest = &caps[2];
        let suffix = match rest.get(rest.len().saturating_sub(4)..) {
            Some(suffix) if rest.len() > 8 => suffix,
            _ => "",
        };
        format!("{}…{suffix}", &caps[1])
    })
}

pub fn redact_secret_keys_each(values: &[String]) -> Vec<Cow<'_, str>> {
    values
        .iter()
        .map(|value| redact_secret_keys(value))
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
    #[case("phx_abcdefghijklmnop", "phx_…mnop")]
    #[case("phvt_abcdefghijklmnop", "phvt_…mnop")]
    #[case("Bearer phx_abcdefghijklmnop", "Bearer phx_…mnop")]
    #[case("\u{feff}\"phs_abcdefghijklmnop\"", "\u{feff}\"phs_…mnop\"")]
    #[case("phx_abc", "phx_…")]
    #[case("phc_abcdefghijklmnop", "phc_abcdefghijklmnop")]
    #[case("user_phx_abcdefghijklmnop", "user_phx_abcdefghijklmnop")]
    #[case("graphs_user", "graphs_user")]
    fn test_redact_secret_keys(#[case] distinct_id: &str, #[case] logged: &str) {
        assert_eq!(redact_secret_keys(distinct_id), logged);
    }
}
