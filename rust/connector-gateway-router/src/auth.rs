//! The scoped service token that authorizes one connector gateway call.
//!
//! Django mints it with `ScopedServiceJwtPurpose`
//! (`products/warehouse_sources/backend/connector_gateway/minting.py`), and
//! the worker verifies it again (`token.py` next to it). The router checks it
//! the same way as `token.verify_request_token` with PyJWT's defaults: HS256,
//! audience `posthog:connector_gateway`, no leeway, and the claims `team_id`,
//! `action`, `request_id` and `body_sha256`. Any key in
//! `CONNECTOR_GATEWAY_JWT_SECRETS` verifies, so a key can rotate.

use std::fmt;
use std::str::FromStr;
use std::time::{SystemTime, UNIX_EPOCH};

use jsonwebtoken::errors::ErrorKind;
use jsonwebtoken::{decode, Algorithm, DecodingKey, Validation};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

pub const JWT_AUDIENCE: &str = "posthog:connector_gateway";

const REQUIRED_CLAIMS: [&str; 6] = [
    "exp",
    "aud",
    "team_id",
    "action",
    "request_id",
    "body_sha256",
];

/// The verification keys: comma-separated, newest first. `Debug` never
/// prints them.
#[derive(Clone, Default)]
pub struct SigningKeys(Vec<String>);

impl SigningKeys {
    pub fn new(keys: impl IntoIterator<Item = String>) -> Self {
        Self(keys.into_iter().collect())
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
}

/// The shortest key the router accepts: 32 bytes, the HS256 output size
/// (RFC 7518, section 3.2).
pub const MIN_KEY_BYTES: usize = 32;

impl SigningKeys {
    /// Whether every key is at least [`MIN_KEY_BYTES`] long.
    pub fn all_long_enough(&self) -> bool {
        self.0.iter().all(|k| k.len() >= MIN_KEY_BYTES)
    }
}

impl FromStr for SigningKeys {
    type Err = String;

    /// The same parse as `token.parse_signing_keys`.
    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Ok(Self(
            s.split(',')
                .map(str::trim)
                .filter(|k| !k.is_empty())
                .map(str::to_string)
                .collect(),
        ))
    }
}

impl fmt::Debug for SigningKeys {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "SigningKeys({} keys)", self.0.len())
    }
}

/// The claims of a verified token.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RequestClaims {
    pub team_id: i64,
    pub action: String,
    pub request_id: String,
    pub body_sha256: String,
}

/// Why the router refused a call's token. The label is the `reason` of
/// `connector_router_auth_failures_total`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AuthFailure {
    NoKeys,
    MissingToken,
    Malformed,
    BadSignature,
    Expired,
    NotYetValid,
    WrongAudience,
    InvalidClaims,
    ActionMismatch,
    RequestIdMismatch,
    BodyMismatch,
    DuplicateHeader,
}

impl AuthFailure {
    pub fn as_str(self) -> &'static str {
        match self {
            AuthFailure::NoKeys => "no_keys",
            AuthFailure::MissingToken => "missing_token",
            AuthFailure::Malformed => "malformed",
            AuthFailure::BadSignature => "bad_signature",
            AuthFailure::Expired => "expired",
            AuthFailure::NotYetValid => "not_yet_valid",
            AuthFailure::WrongAudience => "wrong_audience",
            AuthFailure::InvalidClaims => "invalid_claims",
            AuthFailure::ActionMismatch => "action_mismatch",
            AuthFailure::RequestIdMismatch => "request_id_mismatch",
            AuthFailure::BodyMismatch => "body_mismatch",
            AuthFailure::DuplicateHeader => "duplicate_header",
        }
    }

    /// The message the caller gets with `UNAUTHENTICATED`.
    pub fn message(self) -> &'static str {
        match self {
            AuthFailure::NoKeys => "the router has no token verification keys",
            AuthFailure::MissingToken => "the call has no bearer token",
            AuthFailure::Malformed => "the token is malformed",
            AuthFailure::BadSignature => "the token signature is not valid",
            AuthFailure::Expired => "the token has expired",
            AuthFailure::NotYetValid => "the token is not yet valid",
            AuthFailure::WrongAudience => "the token is for another audience",
            AuthFailure::InvalidClaims => "the token claims are not valid",
            AuthFailure::ActionMismatch => "the token was minted for another action",
            AuthFailure::RequestIdMismatch => "the token was minted for another request id",
            AuthFailure::BodyMismatch => "the token was minted for another body",
            AuthFailure::DuplicateHeader => {
                "the call repeats the authorization, action or request id header"
            }
        }
    }
}

/// The token of an `authorization: Bearer <token>` value, parsed like the
/// worker does: the scheme is case-insensitive and the token is trimmed.
pub fn bearer_token(authorization: Option<&str>) -> Result<&str, AuthFailure> {
    let value = authorization.unwrap_or("");
    let (scheme, token) = value.split_once(' ').unwrap_or((value, ""));
    let token = token.trim();
    if !scheme.eq_ignore_ascii_case("bearer") || token.is_empty() {
        return Err(AuthFailure::MissingToken);
    }
    Ok(token)
}

/// The lowercase hex sha256 of the exact body bytes, as `token.body_sha256`.
pub fn body_sha256(body: &[u8]) -> String {
    format!("{:x}", Sha256::digest(body))
}

/// Seconds since the Unix epoch.
pub fn unix_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

/// Verifies tokens with every configured key.
pub struct TokenVerifier {
    keys: Vec<DecodingKey>,
    validation: Validation,
    clock: fn() -> f64,
}

impl TokenVerifier {
    pub fn new(keys: &SigningKeys) -> Self {
        // jsonwebtoken only checks the signature and the algorithm here. The
        // claims are checked in `claims` with PyJWT's rules, which differ in
        // the leeway and at the second of expiry.
        let mut validation = Validation::new(Algorithm::HS256);
        validation.required_spec_claims.clear();
        validation.validate_exp = false;
        validation.validate_nbf = false;
        validation.leeway = 0;
        Self {
            keys: keys
                .0
                .iter()
                .map(|k| DecodingKey::from_secret(k.as_bytes()))
                .collect(),
            validation,
            clock: unix_now,
        }
    }

    /// For tests: verify at the time `clock` returns, in seconds since the
    /// Unix epoch.
    pub fn with_clock(mut self, clock: fn() -> f64) -> Self {
        self.clock = clock;
        self
    }

    /// Verify `token` at the time `now`, in seconds since the Unix epoch.
    pub fn verify_at(&self, token: &str, now: f64) -> Result<RequestClaims, AuthFailure> {
        if self.keys.is_empty() {
            return Err(AuthFailure::NoKeys);
        }
        for key in &self.keys {
            match decode::<Map<String, Value>>(token, key, &self.validation) {
                Ok(data) => return claims(&data.claims, now),
                Err(e) if matches!(e.kind(), ErrorKind::InvalidSignature) => continue,
                Err(e) => {
                    return Err(match e.kind() {
                        ErrorKind::InvalidAlgorithm => AuthFailure::BadSignature,
                        _ => AuthFailure::Malformed,
                    })
                }
            }
        }
        Err(AuthFailure::BadSignature)
    }

    pub fn verify(&self, token: &str) -> Result<RequestClaims, AuthFailure> {
        self.verify_at(token, (self.clock)())
    }
}

/// PyJWT reads a time claim with `int(...)`: a number, truncated.
fn time_claim(payload: &Map<String, Value>, name: &str) -> Result<Option<f64>, AuthFailure> {
    match payload.get(name) {
        None => Ok(None),
        Some(Value::Number(n)) => n
            .as_f64()
            .map(|v| Some(v.trunc()))
            .ok_or(AuthFailure::InvalidClaims),
        Some(_) => Err(AuthFailure::InvalidClaims),
    }
}

/// The checks of PyJWT's `decode` with a leeway of 0, in its order, then the
/// claim types of `token._claims`.
fn claims(payload: &Map<String, Value>, now: f64) -> Result<RequestClaims, AuthFailure> {
    if REQUIRED_CLAIMS.iter().any(|c| !payload.contains_key(*c)) {
        return Err(AuthFailure::InvalidClaims);
    }
    if let Some(iat) = time_claim(payload, "iat")? {
        if iat > now {
            return Err(AuthFailure::NotYetValid);
        }
    }
    if let Some(nbf) = time_claim(payload, "nbf")? {
        if nbf > now {
            return Err(AuthFailure::NotYetValid);
        }
    }
    if let Some(exp) = time_claim(payload, "exp")? {
        if exp <= now {
            return Err(AuthFailure::Expired);
        }
    }
    let audience_ok = match &payload["aud"] {
        Value::String(aud) => aud == JWT_AUDIENCE,
        Value::Array(auds) => {
            if auds.iter().any(|a| !a.is_string()) {
                return Err(AuthFailure::WrongAudience);
            }
            auds.iter().any(|a| a.as_str() == Some(JWT_AUDIENCE))
        }
        _ => false,
    };
    if !audience_ok {
        return Err(AuthFailure::WrongAudience);
    }

    // `bool` is not a JSON number, so `as_i64` refuses it as the worker does.
    let team_id = payload["team_id"]
        .as_i64()
        .ok_or(AuthFailure::InvalidClaims)?;
    let string = |name: &str| {
        payload[name]
            .as_str()
            .map(str::to_string)
            .ok_or(AuthFailure::InvalidClaims)
    };
    Ok(RequestClaims {
        team_id,
        action: string("action")?,
        request_id: string("request_id")?,
        body_sha256: string("body_sha256")?,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use jsonwebtoken::{encode, EncodingKey, Header};
    use serde_json::json;

    const KEY: &str = "unit-test-key";
    const NOW: f64 = 1_800_000_000.5;

    fn sign(claims: Value, key: &str, algorithm: Algorithm) -> String {
        encode(
            &Header::new(algorithm),
            &claims,
            &EncodingKey::from_secret(key.as_bytes()),
        )
        .unwrap()
    }

    fn valid() -> Value {
        json!({
            "team_id": 7,
            "action": "source.discover_schemas",
            "request_id": "req-1",
            "body_sha256": body_sha256(b"{}"),
            "exp": NOW as i64 + 60,
            "aud": JWT_AUDIENCE,
        })
    }

    fn with(field: &str, value: Value) -> Value {
        let mut claims = valid();
        claims[field] = value;
        claims
    }

    fn without(field: &str) -> Value {
        let mut claims = valid();
        claims.as_object_mut().unwrap().remove(field);
        claims
    }

    fn verifier(keys: &[&str]) -> TokenVerifier {
        TokenVerifier::new(&SigningKeys::new(keys.iter().map(|k| k.to_string())))
    }

    #[test]
    fn test_valid_token() {
        let token = sign(valid(), KEY, Algorithm::HS256);
        assert_eq!(
            verifier(&[KEY]).verify_at(&token, NOW),
            Ok(RequestClaims {
                team_id: 7,
                action: "source.discover_schemas".to_string(),
                request_id: "req-1".to_string(),
                body_sha256: body_sha256(b"{}"),
            })
        );
    }

    #[test]
    fn test_any_configured_key_verifies() {
        let token = sign(valid(), KEY, Algorithm::HS256);
        assert!(verifier(&["new-key", KEY]).verify_at(&token, NOW).is_ok());
        assert!(verifier(&[KEY, "old-key"]).verify_at(&token, NOW).is_ok());
    }

    #[test]
    fn test_refused_tokens() {
        let exp = NOW as i64;
        let cases: Vec<(&str, String, &[&str], AuthFailure)> = vec![
            (
                "other key",
                sign(valid(), "other", Algorithm::HS256),
                &[KEY],
                AuthFailure::BadSignature,
            ),
            (
                "no keys",
                sign(valid(), KEY, Algorithm::HS256),
                &[],
                AuthFailure::NoKeys,
            ),
            (
                "HS512",
                sign(valid(), KEY, Algorithm::HS512),
                &[KEY],
                AuthFailure::BadSignature,
            ),
            (
                "not a jwt",
                "abc.def".to_string(),
                &[KEY],
                AuthFailure::Malformed,
            ),
            (
                "expired a second ago",
                sign(with("exp", json!(exp - 1)), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::Expired,
            ),
            // PyJWT: `exp <= now` has expired, with no leeway.
            (
                "expires this second",
                sign(with("exp", json!(exp)), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::Expired,
            ),
            (
                "exp is a string",
                sign(with("exp", json!("soon")), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::InvalidClaims,
            ),
            (
                "nbf in the future",
                sign(with("nbf", json!(exp + 5)), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::NotYetValid,
            ),
            (
                "iat in the future",
                sign(with("iat", json!(exp + 5)), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::NotYetValid,
            ),
            (
                "wrong audience",
                sign(
                    with("aud", json!("posthog:exported_asset")),
                    KEY,
                    Algorithm::HS256,
                ),
                &[KEY],
                AuthFailure::WrongAudience,
            ),
            (
                "audience list without ours",
                sign(with("aud", json!(["a", "b"])), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::WrongAudience,
            ),
            (
                "no audience",
                sign(without("aud"), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::InvalidClaims,
            ),
            (
                "no exp",
                sign(without("exp"), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::InvalidClaims,
            ),
            (
                "no body hash",
                sign(without("body_sha256"), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::InvalidClaims,
            ),
            (
                "team id is a string",
                sign(with("team_id", json!("7")), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::InvalidClaims,
            ),
            (
                "team id is a bool",
                sign(with("team_id", json!(true)), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::InvalidClaims,
            ),
            (
                "action is a number",
                sign(with("action", json!(1)), KEY, Algorithm::HS256),
                &[KEY],
                AuthFailure::InvalidClaims,
            ),
        ];
        for (name, token, keys, expected) in cases {
            assert_eq!(
                verifier(keys).verify_at(&token, NOW),
                Err(expected),
                "{name}"
            );
        }
    }

    #[test]
    fn test_audience_list_with_ours_passes() {
        let token = sign(
            with("aud", json!(["other", JWT_AUDIENCE])),
            KEY,
            Algorithm::HS256,
        );
        assert!(verifier(&[KEY]).verify_at(&token, NOW).is_ok());
    }

    #[test]
    fn test_bearer_token() {
        let cases = [
            (Some("Bearer abc"), Ok("abc")),
            (Some("bearer  abc "), Ok("abc")),
            (Some("BEARER abc"), Ok("abc")),
            (Some("Basic abc"), Err(AuthFailure::MissingToken)),
            (Some("Bearer"), Err(AuthFailure::MissingToken)),
            (Some("Bearer "), Err(AuthFailure::MissingToken)),
            (Some("abc"), Err(AuthFailure::MissingToken)),
            (None, Err(AuthFailure::MissingToken)),
        ];
        for (value, expected) in cases {
            assert_eq!(bearer_token(value), expected, "{value:?}");
        }
    }

    #[test]
    fn test_signing_keys_parse_and_redact() {
        let keys: SigningKeys = " new , old,, ".parse().unwrap();
        assert_eq!(keys.0, vec!["new".to_string(), "old".to_string()]);
        assert_eq!(format!("{keys:?}"), "SigningKeys(2 keys)");
        assert!("".parse::<SigningKeys>().unwrap().is_empty());
    }

    #[test]
    fn test_body_sha256_is_lowercase_hex() {
        assert_eq!(
            body_sha256(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
    }
}
