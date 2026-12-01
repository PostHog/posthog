use std::borrow::Cow;
use std::fmt;

/// A validated project API token.
///
/// Can only be constructed via [`Token::parse`], which enforces:
/// - Non-empty, max 200 characters
/// - Only ASCII alphanumeric, underscore, and hyphen
/// - No secret-key prefix (see [`SECRET_KEY_PREFIXES`])
///
/// This character class (`[a-zA-Z0-9_-]`) is safe to interpolate into
/// single-quoted JS strings — it provably cannot break out of the quote.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Token(String);

/// Error returned when a raw string fails token validation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TokenError {
    Empty,
    TooLong,
    InvalidCharacters,
    SecretKey,
}

/// Secret keys are rejected before any cache lookup, so they never reach the
/// cache-key strings that Redis and S3 error paths log.
const SECRET_KEY_PREFIXES: [&str; 7] = ["phx_", "phs_", "pha_", "phr_", "phh_", "phe_", "phvt_"];

impl fmt::Display for TokenError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            TokenError::Empty => write!(f, "Token not provided"),
            TokenError::TooLong => write!(f, "Token too long"),
            TokenError::InvalidCharacters => write!(f, "Invalid token format"),
            TokenError::SecretKey => write!(
                f,
                "This is a secret key, not a project token. Use your project token, which starts with phc_, and rotate this key."
            ),
        }
    }
}

impl Token {
    /// Parse and validate a raw token string.
    ///
    /// Matches Django's `BaseRemoteConfigAPIView.check_token`.
    pub fn parse(raw: &str) -> Result<Self, TokenError> {
        if raw.is_empty() {
            return Err(TokenError::Empty);
        }
        if SECRET_KEY_PREFIXES.iter().any(|prefix| {
            raw.get(..prefix.len())
                .is_some_and(|p| p.eq_ignore_ascii_case(prefix))
        }) {
            return Err(TokenError::SecretKey);
        }
        if raw.len() > 200 {
            return Err(TokenError::TooLong);
        }
        if !raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        {
            return Err(TokenError::InvalidCharacters);
        }
        Ok(Token(raw.to_owned()))
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for Token {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

/// Keeps `phc_` project tokens whole, because they are public and identify the project in logs.
/// Any other value in a token field can be a private key, so none of it is logged.
pub fn loggable_token(token: &str) -> Cow<'_, str> {
    if token.starts_with("phc_") {
        return Cow::Borrowed(token);
    }
    Cow::Borrowed("<redacted>")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_valid_tokens() {
        assert!(Token::parse("phc_abc123").is_ok());
        assert!(Token::parse("phc_leDMtGUQ1TDiPxotanVngOdEsShwcpDsLFLROFcGK9W").is_ok());
        assert!(Token::parse("some-old-token_with-dashes").is_ok());
        assert!(Token::parse("a").is_ok());
    }

    #[test]
    fn test_empty_token() {
        assert_eq!(Token::parse(""), Err(TokenError::Empty));
    }

    #[test]
    fn test_overlong_token() {
        assert_eq!(Token::parse(&"a".repeat(201)), Err(TokenError::TooLong));
        assert!(Token::parse(&"a".repeat(200)).is_ok());
    }

    #[test]
    fn test_invalid_characters() {
        for input in [
            "token with spaces",
            "token/with/slashes",
            "token.with.dots",
            "token<script>",
            "token'inject",
            "token\"quote",
            "token\nline",
            "token\0null",
        ] {
            assert_eq!(
                Token::parse(input),
                Err(TokenError::InvalidCharacters),
                "Expected InvalidCharacters for {input:?}"
            );
        }
    }

    #[test]
    fn test_secret_key_prefixes_rejected() {
        for prefix in SECRET_KEY_PREFIXES {
            let input = format!("{prefix}testonlynotarealkey0001");
            assert_eq!(
                Token::parse(&input),
                Err(TokenError::SecretKey),
                "Expected SecretKey for {input:?}"
            );
        }
        assert_eq!(
            Token::parse("PHX_testonlynotarealkey0001"),
            Err(TokenError::SecretKey)
        );
        assert_eq!(
            Token::parse("phx_testonly.notarealkey"),
            Err(TokenError::SecretKey)
        );
        assert!(Token::parse("phc_testonlyprojecttoken").is_ok());
        assert!(Token::parse("legacy_phx_lookalike").is_ok());
    }

    #[test]
    fn test_as_str_roundtrip() {
        let token = Token::parse("phc_test123").unwrap();
        assert_eq!(token.as_str(), "phc_test123");
    }

    #[test]
    fn test_loggable_token() {
        assert_eq!(
            loggable_token("phc_abcdefghijklmnop"),
            "phc_abcdefghijklmnop"
        );
        assert_eq!(loggable_token("phx_abcdefghijklmnop"), "<redacted>");
        assert_eq!(loggable_token("legacy-token-value"), "<redacted>");
    }
}
