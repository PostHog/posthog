/// capture-logs replaces a secret key with this digest, which has the form of `secure_value`.
const SECRET_KEY_DIGEST_PREFIX: &str = "sha256$";
pub const AUTH_TYPE_HEADER: &str = "auth-type";
pub const AUTH_TYPE_SECRET_KEY: &str = "secret_key";
pub const SECRET_KEY_SCOPE: &str = "logs:write";

pub fn is_secret_key_digest(token: &str) -> bool {
    token.starts_with(SECRET_KEY_DIGEST_PREFIX)
}
