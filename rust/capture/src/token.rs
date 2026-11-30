use std::borrow::Cow;
use std::error::Error;
use std::fmt::Display;

/// Validate that a token is the correct shape

#[derive(Clone, Debug, PartialEq)]
pub enum InvalidTokenReason {
    Empty,

    // ignoring for now, as serde and the type system save us but we need to error properly
    // IsNotString,
    TooLong,
    NotAscii,
    PersonalApiKey,
    SecretKey,
    NullByte,
}

impl InvalidTokenReason {
    pub fn reason(&self) -> &str {
        match *self {
            Self::Empty => "empty",
            Self::NotAscii => "not_ascii",
            // Self::IsNotString => "not_string",
            Self::TooLong => "too_long",
            Self::PersonalApiKey => "personal_api_key",
            Self::SecretKey => "secret_key",
            Self::NullByte => "null_byte",
        }
    }
}

const SECRET_KEY_PREFIXES: [&str; 5] = ["phs_", "pha_", "phr_", "phh_", "phe_"];

impl Display for InvalidTokenReason {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        write!(f, "{}", self.reason())
    }
}

impl Error for InvalidTokenReason {
    fn description(&self) -> &str {
        self.reason()
    }
}

/// Check if a token is the right shape. It may not actually be a valid token! We don't validate
/// these at the edge yet.
pub fn validate_token(token: &str) -> Result<(), InvalidTokenReason> {
    if token.is_empty() {
        return Err(InvalidTokenReason::Empty);
    }

    if token.len() > 64 {
        return Err(InvalidTokenReason::TooLong);
    }

    if !token.is_ascii() {
        return Err(InvalidTokenReason::NotAscii);
    }

    if has_part_with_prefix(token, &["phx_"]) {
        return Err(InvalidTokenReason::PersonalApiKey);
    }

    if has_part_with_prefix(token, &SECRET_KEY_PREFIXES) {
        return Err(InvalidTokenReason::SecretKey);
    }

    // We refuse tokens with null bytes
    if token.contains('\0') {
        return Err(InvalidTokenReason::NullByte);
    }

    Ok(())
}

// Checks each run of token characters, so that a secret behind a separator, such as
// `Bearer phx_…` or ` phx_…`, is also found. A real project token is a single run.
fn has_part_with_prefix(token: &str, prefixes: &[&str]) -> bool {
    token
        .split(|c: char| !is_token_char(c))
        .any(|part| prefixes.iter().any(|prefix| part.starts_with(prefix)))
}

fn is_token_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_' || c == '-'
}

pub(crate) fn mask_token(value: &str) -> String {
    if value.len() < 16 || !value.is_ascii() {
        return "********".to_string();
    }
    format!("{}...{}", &value[..4], &value[value.len() - 4..])
}

// A legacy project token has the same shape as a legacy personal API key, and a client can
// append a secret after a project token, so only a single `phc_` run is logged whole.
pub(crate) fn loggable_token(token: &str) -> Cow<'_, str> {
    if token.starts_with("phc_") && token.chars().all(is_token_char) {
        Cow::Borrowed(token)
    } else {
        Cow::Owned(mask_token(token))
    }
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use crate::token::{loggable_token, validate_token, InvalidTokenReason};

    #[test]
    fn blocks_empty_tokens() {
        let valid = validate_token("");

        assert!(valid.is_err());
        assert_eq!(valid.unwrap_err(), InvalidTokenReason::Empty);
    }

    #[test]
    fn blocks_too_long_tokens() {
        let valid =
            validate_token("xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx");

        assert!(valid.is_err());
        assert_eq!(valid.unwrap_err(), InvalidTokenReason::TooLong);
    }

    #[test]
    fn blocks_invalid_ascii() {
        let valid = validate_token("🦀");

        assert!(valid.is_err());
        assert_eq!(valid.unwrap_err(), InvalidTokenReason::NotAscii);
    }

    #[rstest]
    #[case::personal_api_key("phx_hellothere", InvalidTokenReason::PersonalApiKey)]
    #[case::secret_api_token("phs_hellothere", InvalidTokenReason::SecretKey)]
    #[case::oauth_access_token("pha_hellothere", InvalidTokenReason::SecretKey)]
    #[case::oauth_refresh_token("phr_hellothere", InvalidTokenReason::SecretKey)]
    #[case::heatmap_screenshot_secret("phh_hellothere", InvalidTokenReason::SecretKey)]
    #[case::gateway_token("phe_hellothere", InvalidTokenReason::SecretKey)]
    #[case::repeated_scheme("Bearer phx_hellothere", InvalidTokenReason::PersonalApiKey)]
    #[case::leading_space(" phx_hellothere", InvalidTokenReason::PersonalApiKey)]
    #[case::after_comma("Bearer,phs_hellothere", InvalidTokenReason::SecretKey)]
    fn blocks_posthog_secrets(#[case] token: &str, #[case] reason: InvalidTokenReason) {
        assert_eq!(validate_token(token), Err(reason));
    }

    #[rstest]
    #[case::project_token("phc_0123456789abcdef", "phc_0123456789abcdef")]
    #[case::key_after_project_token("phc_0123 phx_0123456789abcdef", "phc_...cdef")]
    #[case::legacy_token("0123456789abcdef0123456789abcdef0123456789a", "0123...789a")]
    #[case::personal_api_key("phx_0123456789abcdef", "phx_...cdef")]
    #[case::short_value("abc", "********")]
    #[case::non_ascii_value("🦀🦀🦀🦀🦀🦀🦀🦀", "********")]
    fn logs_only_project_tokens_whole(#[case] token: &str, #[case] expected: &str) {
        assert_eq!(loggable_token(token), expected);
    }

    #[test]
    fn blocks_null_byte() {
        let valid = validate_token("hello\0there");

        assert!(valid.is_err());
        assert_eq!(valid.unwrap_err(), InvalidTokenReason::NullByte);
    }
}
