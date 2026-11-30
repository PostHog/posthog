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

    use crate::token::{validate_token, InvalidTokenReason};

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
}
