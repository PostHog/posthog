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

const PROJECT_TOKEN_PREFIX: &str = "phc_";

/// Displays a token for logs and spans.
///
/// Project tokens are public, so only a value with the exact project token shape
/// (`phc_` and 43 or 44 ASCII letters and digits) is shown in full. Unprefixed project
/// tokens have the same shape as pre-`phx_` personal API keys, which stay valid, so
/// every other value shows only its kind, such as `<redacted:unprefixed>`. The exact
/// length also hides a secret that a client appends to a real project token.
pub struct LoggableToken<'a>(pub &'a str);

impl LoggableToken<'_> {
    fn is_project_token(&self) -> bool {
        self.0
            .strip_prefix(PROJECT_TOKEN_PREFIX)
            .is_some_and(|rest| {
                (43..=44).contains(&rest.len()) && rest.bytes().all(|b| b.is_ascii_alphanumeric())
            })
    }

    fn redacted_kind(&self) -> &'static str {
        let token = self.0;
        if token.is_empty() {
            "empty"
        } else if token.starts_with("phx_")
            || SECRET_KEY_PREFIXES
                .iter()
                .any(|prefix| token.starts_with(prefix))
        {
            "secret"
        } else if token.starts_with("ph") && token.get(3..4) == Some("_") {
            "malformed"
        } else {
            "unprefixed"
        }
    }
}

impl Display for LoggableToken<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        if self.is_project_token() {
            f.write_str(self.0)
        } else {
            write!(f, "<redacted:{}>", self.redacted_kind())
        }
    }
}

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

    if token.starts_with("phx_") {
        return Err(InvalidTokenReason::PersonalApiKey);
    }

    if SECRET_KEY_PREFIXES
        .iter()
        .any(|prefix| token.starts_with(prefix))
    {
        return Err(InvalidTokenReason::SecretKey);
    }

    // We refuse tokens with null bytes
    if token.contains('\0') {
        return Err(InvalidTokenReason::NullByte);
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use crate::token::{validate_token, InvalidTokenReason, LoggableToken};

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
    fn blocks_posthog_secrets(#[case] token: &str, #[case] reason: InvalidTokenReason) {
        assert_eq!(validate_token(token), Err(reason));
    }

    #[test]
    fn blocks_null_byte() {
        let valid = validate_token("hello\0there");

        assert!(valid.is_err());
        assert_eq!(valid.unwrap_err(), InvalidTokenReason::NullByte);
    }

    const PROJECT_TOKEN_43: &str = "phc_TestOnlyProjectToken00000000000000000000000";
    const PROJECT_TOKEN_44: &str = "phc_TestOnlyProjectToken000000000000000000000000";

    #[rstest]
    #[case::project_token_43(PROJECT_TOKEN_43, PROJECT_TOKEN_43)]
    #[case::project_token_44(PROJECT_TOKEN_44, PROJECT_TOKEN_44)]
    #[case::project_token_too_short("phc_TestOnlyProjectToken", "<redacted:malformed>")]
    #[case::secret_appended_to_project_token(
        "phc_TestOnlyProjectToken00000000000000000000000phx_x",
        "<redacted:malformed>"
    )]
    #[case::project_token_with_url_safe_chars(
        "phc_TestOnlyProjectToken000000000000000000000-_",
        "<redacted:malformed>"
    )]
    #[case::unprefixed_token(
        "testonly-not-a-real-legacy-personal-key-001",
        "<redacted:unprefixed>"
    )]
    #[case::personal_api_key("phx_testonlynotarealpersonalkey0001", "<redacted:secret>")]
    #[case::secret_api_token("phs_testonlynotarealsecret0001", "<redacted:secret>")]
    #[case::empty("", "<redacted:empty>")]
    fn loggable_token_shows_only_project_tokens(#[case] token: &str, #[case] logged: &str) {
        assert_eq!(LoggableToken(token).to_string(), logged);
    }
}
