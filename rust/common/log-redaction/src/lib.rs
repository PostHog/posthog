use std::borrow::Cow;
use std::sync::LazyLock;

use regex::{Captures, Regex};
use url::Url;

const REDACTED: &str = "[REDACTED]";

const CREDENTIAL_QUERY_PARAMS: &[&str] = &[
    "token",
    "api_key",
    "personal_api_key",
    "access_token",
    "refresh_token",
    "id_token",
    "client_secret",
    "secret",
    "password",
    "passwd",
    "code",
    "signature",
    "x-amz-signature",
    "x-amz-credential",
    "x-amz-security-token",
    "x-goog-signature",
    "x-goog-credential",
    "sig",
    "key",
    "apikey",
    "api-key",
    "appid",
    "auth",
    "auth_token",
    "code_verifier",
    "client_assertion",
    "subject_token",
    "actor_token",
    "id_token_hint",
];

const SPECIAL_SCHEMES: &[&str] = &["http", "https", "ws", "wss", "ftp"];

const UNDERSCORE: &str = "(?:_|%5[Ff])";
const HYPHEN: &str = "(?:-|%2[Dd])";

static CREDENTIAL_NAME_SUFFIX: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"[_.-](?:secret|token|password|passwd|signature|credential|api[_-]?key)$")
        .expect("the credential name suffix pattern is valid")
});

static SCHEME: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[\x00-\x20]*([A-Za-z][A-Za-z0-9+.-]*):").expect("the scheme pattern is valid")
});

static SCHEME_RELATIVE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.-]*:)?//")
        .expect("the scheme-relative pattern is valid")
});

static SECRET_SHAPE: LazyLock<Regex> = LazyLock::new(|| {
    let shapes = [
        format!("ph[sxarhe]{UNDERSCORE}{}+", body("A-Za-z0-9")),
        format!(r"(?i:bearer)(?:\s|%20|\+)+{}+", body("A-Za-z0-9._~+/=-")),
        format!(
            "ghs{UNDERSCORE}{}+{UNDERSCORE}{}+",
            body("A-Za-z0-9"),
            body("A-Za-z0-9_.-")
        ),
        format!("gh[pousr]{UNDERSCORE}{}+", body("A-Za-z0-9")),
        format!("github{UNDERSCORE}pat{UNDERSCORE}{}+", body("A-Za-z0-9_")),
        format!("sk{HYPHEN}ant{HYPHEN}{}+", body("A-Za-z0-9_-")),
        format!("sk{HYPHEN}{}{{16,}}", body("A-Za-z0-9_-")),
        format!("xox[bpa]{HYPHEN}{}+", body("A-Za-z0-9-")),
        format!("xapp{HYPHEN}{}+", body("A-Za-z0-9-")),
    ];
    Regex::new(&format!(
        r"(?:\b|(?P<encoded>%[0-9A-Fa-f]{{2}}))(?:{})",
        shapes.join("|")
    ))
    .expect("the secret shape patterns are valid")
});

fn body(chars: &str) -> String {
    format!("(?:[{chars}]|%[0-9A-Fa-f]{{2}})")
}

pub fn scrub_url_for_logs(input: &str) -> String {
    let text = clear_parsed_user_info(strip_user_info(input));
    let without_fragment = text.split('#').next().unwrap_or_default();
    let with_params_redacted = match without_fragment.split_once('?') {
        Some((head, query)) => format!("{head}?{}", redact_credential_params(query)),
        None => without_fragment.to_owned(),
    };
    SECRET_SHAPE
        .replace_all(&with_params_redacted, |found: &Captures| {
            let encoded = found.name("encoded").map_or("", |prefix| prefix.as_str());
            format!("{encoded}{REDACTED}")
        })
        .into_owned()
}

fn strip_user_info(text: &str) -> Cow<'_, str> {
    let Some((start, special)) = authority_start(text) else {
        return Cow::Borrowed(text);
    };
    let end = delimiter_after(text, start, special);
    let mut at = text[start..end].rfind('@').map(|offset| start + offset);
    if at.is_none() && has_invalid_port(&text[start..end]) {
        if let Some(following) = text[end..].find('@').map(|offset| end + offset) {
            let limit = delimiter_after(text, following, special);
            at = text[start..limit].rfind('@').map(|offset| start + offset);
        }
    }
    match at {
        Some(at) if sits_in_credential_value(&text[start..at]) => {
            Cow::Owned(format!("{}{REDACTED}", &text[..start]))
        }
        Some(at) => Cow::Owned(format!("{}{}", &text[..start], &text[at + 1..])),
        None => Cow::Borrowed(text),
    }
}

fn sits_in_credential_value(before_at: &str) -> bool {
    let Some(params_start) = before_at.find(['?', '#']) else {
        return false;
    };
    let param = before_at[params_start + 1..]
        .rsplit(['&', '?', '#'])
        .next()
        .unwrap_or_default();
    param
        .split_once('=')
        .is_some_and(|(name, _)| is_credential_name(name))
}

// The URL parser removes tabs and newlines before it reads the scheme, so `ht\tps://user:pw@host`
// still carries user info that the text scan above cannot see.
fn clear_parsed_user_info(text: Cow<'_, str>) -> Cow<'_, str> {
    let Ok(mut url) = Url::parse(&text) else {
        return text;
    };
    if url.username().is_empty() && url.password().is_none() {
        return text;
    }
    if url.set_username("").is_err() || url.set_password(None).is_err() {
        return text;
    }
    Cow::Owned(url.into())
}

fn authority_start(text: &str) -> Option<(usize, bool)> {
    if let Some(scheme) = SCHEME.captures(text) {
        let is_special = SPECIAL_SCHEMES
            .iter()
            .any(|special| special.eq_ignore_ascii_case(&scheme[1]));
        if is_special {
            let after_colon = scheme[0].len();
            let rest = &text[after_colon..];
            let slashes = rest.len() - rest.trim_start_matches(['/', '\\']).len();
            return Some((after_colon + slashes, true));
        }
    }
    SCHEME_RELATIVE
        .find(text)
        .map(|prefix| (prefix.end(), false))
}

fn delimiter_after(text: &str, start: usize, special: bool) -> usize {
    text[start..]
        .find(|c: char| matches!(c, '/' | '?' | '#') || (special && c == '\\'))
        .map_or(text.len(), |offset| start + offset)
}

fn has_invalid_port(authority: &str) -> bool {
    let (host, port) = if authority.starts_with('[') {
        let after_bracket = authority
            .find(']')
            .map_or(authority, |close| &authority[close + 1..]);
        (
            authority,
            after_bracket.strip_prefix(':').unwrap_or(after_bracket),
        )
    } else {
        match authority.split_once(':') {
            Some(host_and_port) => host_and_port,
            None => return false,
        }
    };
    authority.contains(':') && (host.is_empty() || !port.chars().all(|c| c.is_ascii_digit()))
}

fn redact_credential_params(query: &str) -> String {
    query
        .split('&')
        .map(|param| match param.split_once('=') {
            Some((name, _)) if is_credential_name(name) => Cow::Owned(format!("{name}={REDACTED}")),
            _ => Cow::Borrowed(param),
        })
        .collect::<Vec<_>>()
        .join("&")
}

fn is_credential_name(raw_name: &str) -> bool {
    let name = unquote_plus(&raw_name.replace(['\t', '\n', '\r'], "")).to_lowercase();
    CREDENTIAL_QUERY_PARAMS.contains(&name.as_str()) || CREDENTIAL_NAME_SUFFIX.is_match(&name)
}

fn unquote_plus(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        let escaped = bytes
            .get(index + 1..index + 3)
            .filter(|_| bytes[index] == b'%')
            .filter(|hex| hex.iter().all(u8::is_ascii_hexdigit))
            .and_then(|hex| std::str::from_utf8(hex).ok())
            .and_then(|hex| u8::from_str_radix(hex, 16).ok());
        match (escaped, bytes[index]) {
            (Some(byte), _) => {
                decoded.push(byte);
                index += 3;
            }
            (None, b'+') => {
                decoded.push(b' ');
                index += 1;
            }
            (None, byte) => {
                decoded.push(byte);
                index += 1;
            }
        }
    }
    String::from_utf8_lossy(&decoded).into_owned()
}

#[cfg(test)]
mod tests {
    use super::scrub_url_for_logs;

    #[test]
    fn scrubs_credentials_and_keeps_the_rest() {
        let long_unicode_url = format!(
            "https://example.com/{}?q=caf%C3%A9&lang=日本",
            "日本語-ünïcödé/".repeat(200)
        );
        let cases: Vec<(&str, String, String)> = vec![
            ("user_info", "https://user:hunter2@example.com/a?b=1".into(), "https://example.com/a?b=1".into()),
            ("user_only", "https://user@example.com/a".into(), "https://example.com/a".into()),
            ("scheme_relative_user_info", "//user:pw@example.com/x".into(), "//example.com/x".into()),
            ("leading_whitespace_user_info", " \nhttps://user:pw@example.com/x".into(), " \nhttps://example.com/x".into()),
            ("unparseable_with_at", "http://user:p@ss@[::1/path".into(), "http://[::1/path".into()),
            ("triple_slash_user_info", "https:///user:pw@example.com/a".into(), "https:///example.com/a".into()),
            ("backslash_user_info", "https:\\\\user:pw@example.com\\a".into(), "https:\\\\example.com\\a".into()),
            ("backslash_at_in_path_kept", "https://example.com\\@me".into(), "https://example.com\\@me".into()),
            ("slash_in_password", "postgres://u:ab/cd@example.com/db".into(), "postgres://example.com/db".into()),
            ("question_mark_in_password", "redis://:pa?ss@example.com".into(), "redis://example.com".into()),
            ("hash_in_password", "redis://:pa#ss@example.com/0".into(), "redis://example.com/0".into()),
            ("empty_port_before_delimiter", "redis://:?fake@example.com/0".into(), "redis://example.com/0".into()),
            ("file_path_at_kept", "file:///build@cache/report.log".into(), "file:///build@cache/report.log".into()),
            ("tab_in_scheme_user_info", "ht\ttps://user:pw@example.com/a".into(), "https://example.com/a".into()),
            ("control_chars_in_param_name", "https://example.com/?to\tken=a&b=1".into(), "https://example.com/?to\tken=[REDACTED]&b=1".into()),
            ("mailto_kept", "mailto:someone@example.com".into(), "mailto:someone@example.com".into()),
            ("at_in_path_kept", "https://example.com/users/@me".into(), "https://example.com/users/@me".into()),
            ("fragment_dropped", "https://example.com/a?b=1#access_token=abc".into(), "https://example.com/a?b=1".into()),
            ("token", "https://example.com/?Token=abc".into(), "https://example.com/?Token=[REDACTED]".into()),
            ("api_key", "https://example.com/?API_KEY=abc".into(), "https://example.com/?API_KEY=[REDACTED]".into()),
            ("personal_api_key", "https://example.com/?personal_api_key=abc".into(), "https://example.com/?personal_api_key=[REDACTED]".into()),
            ("oauth_tokens", "https://example.com/cb?Access_Token=a&refresh_token=b&ID_TOKEN=c".into(), "https://example.com/cb?Access_Token=[REDACTED]&refresh_token=[REDACTED]&ID_TOKEN=[REDACTED]".into()),
            ("secrets_and_passwords", "https://example.com/?client_secret=a&Secret=b&password=c&PASSWD=d".into(), "https://example.com/?client_secret=[REDACTED]&Secret=[REDACTED]&password=[REDACTED]&PASSWD=[REDACTED]".into()),
            ("credential_name_suffixes", "https://example.com/?payment_intent_client_secret=a&csrf-token=b&x_api_key=c&x-api-key=d&event=$feature_flag_called".into(), "https://example.com/?payment_intent_client_secret=[REDACTED]&csrf-token=[REDACTED]&x_api_key=[REDACTED]&x-api-key=[REDACTED]&event=$feature_flag_called".into()),
            ("code_and_signature", "https://example.com/cb?Code=a&state=s&signature=b".into(), "https://example.com/cb?Code=[REDACTED]&state=s&signature=[REDACTED]".into()),
            ("s3_presigned", "https://bucket.example.com/k?X-Amz-Credential=a%2Fb&X-Amz-Expires=60&X-Amz-Security-Token=t&X-Amz-Signature=s".into(), "https://bucket.example.com/k?X-Amz-Credential=[REDACTED]&X-Amz-Expires=60&X-Amz-Security-Token=[REDACTED]&X-Amz-Signature=[REDACTED]".into()),
            ("encoded_param_name", "https://example.com/?api%5Fkey=abc".into(), "https://example.com/?api%5Fkey=[REDACTED]".into()),
            ("unrelated_params_kept_in_order", "https://example.com/p?z=1&utm_source=x&a=%20b&flag&tokenize=y".into(), "https://example.com/p?z=1&utm_source=x&a=%20b&flag&tokenize=y".into()),
            ("public_key_kept", "https://example.com/?project=phc_fakePublicKey123".into(), "https://example.com/?project=phc_fakePublicKey123".into()),
            ("api_key_variants", "https://example.com/?Key=a&apikey=b&API-KEY=c&appid=d&auth=e&auth_token=f".into(), "https://example.com/?Key=[REDACTED]&apikey=[REDACTED]&API-KEY=[REDACTED]&appid=[REDACTED]&auth=[REDACTED]&auth_token=[REDACTED]".into()),
            ("oauth_exchange_params", "https://example.com/t?code_verifier=a&client_assertion=b&subject_token=c&actor_token=d&id_token_hint=e".into(), "https://example.com/t?code_verifier=[REDACTED]&client_assertion=[REDACTED]&subject_token=[REDACTED]&actor_token=[REDACTED]&id_token_hint=[REDACTED]".into()),
            ("azure_and_gcs_signed", "https://store.example.com/b?sv=1&sig=a&X-Goog-Credential=b&X-Goog-Signature=c".into(), "https://store.example.com/b?sv=1&sig=[REDACTED]&X-Goog-Credential=[REDACTED]&X-Goog-Signature=[REDACTED]".into()),
            ("secret_key_in_path", "https://example.com/keys/phx_fakeSecret123/x".into(), "https://example.com/keys/[REDACTED]/x".into()),
            ("secret_key_shapes", "https://example.com/?a=phs_fake1&b=pha_fake2&c=phr_fake3&d=phh_fake4&e=phe_fake5".into(), "https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]&e=[REDACTED]".into()),
            ("bearer", "https://example.com/?h=Bearer%20fake.jwt-token".into(), "https://example.com/?h=[REDACTED]".into()),
            ("bearer_with_space", "Bearer fake.jwt-token sent".into(), "[REDACTED] sent".into()),
            ("bearer_lowercase", "https://example.com/?h=bearer%20fake.jwt-token".into(), "https://example.com/?h=[REDACTED]".into()),
            ("bearer_encoded_token", "https://example.com/?h=Bearer%20fake%2Ejwt%2Dtoken&x=1".into(), "https://example.com/?h=[REDACTED]&x=1".into()),
            ("encoded_token_body", "https://example.com/?a=phx_fake%31secret&b=1".into(), "https://example.com/?a=[REDACTED]&b=1".into()),
            ("bearer_with_slash", "Bearer fake/token+x= sent".into(), "[REDACTED] sent".into()),
            ("secret_after_encoded_delimiter", "https://example.com/?next=%2Fkeys%2Fphx_fakeSecret123".into(), "https://example.com/?next=%2Fkeys%2F[REDACTED]".into()),
            ("secret_with_encoded_separator", "https://example.com/keys/phx%5FfakeSecret123/x".into(), "https://example.com/keys/[REDACTED]/x".into()),
            ("anthropic_and_openai_keys", "https://example.com/?a=sk-ant-fake_key-1&b=sk-fakeFakeFakeFake1234".into(), "https://example.com/?a=[REDACTED]&b=[REDACTED]".into()),
            ("short_sk_kept", "https://example.com/?a=sk-short".into(), "https://example.com/?a=sk-short".into()),
            ("github_tokens", "https://example.com/?a=ghp_fake1&b=gho_fake2&c=ghu_fake3&d=ghs_fake4&e=ghr_fake5&f=github_pat_fake_6".into(), "https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]&e=[REDACTED]&f=[REDACTED]".into()),
            ("slack_tokens", "https://example.com/?a=xoxb-fake-1&b=xoxp-fake-2&c=xoxa-fake-3".into(), "https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]".into()),
            ("shapes_inside_words_kept", "https://example.com/graphs_total/task-0123456789abcdef0123".into(), "https://example.com/graphs_total/task-0123456789abcdef0123".into()),
            ("long_unicode_path", long_unicode_url.clone(), long_unicode_url.clone()),
            ("not_a_url", "plain text".into(), "plain text".into()),
            ("rust_extra_slack_app_token", "https://example.com/?a=1&b=xapp-1-A0FAKE-0000-fakefake".into(), "https://example.com/?a=1&b=[REDACTED]".into()),
            ("rust_extra_stateless_github_installation_token", "https://example.com/repos/ghs_12345_eyJfake.eyJfake.fake-sig_x/x".into(), "https://example.com/repos/[REDACTED]/x".into()),
            ("rust_extra_classic_github_token_keeps_extension", "https://example.com/ghp_fake123.json".into(), "https://example.com/[REDACTED].json".into()),
            ("rust_extra_at_in_credential_value_after_port", "https://example.com:8443?token=left@right&password=second".into(), "https://example.com:8443?token=[REDACTED]&password=[REDACTED]".into()),
            ("rust_extra_at_in_fragment_after_path", "https://example.com:8443/#note@fragment-text".into(), "https://example.com:8443/".into()),
            ("rust_extra_at_in_first_segment_after_port", "https://example.com:8443/users@example.org/members".into(), "https://example.com:8443/users@example.org/members".into()),
            ("rust_extra_slash_in_password_and_at_in_credential", "postgres://u:pa/ss@example.com/db?token=left@right".into(), "postgres://example.com/db?token=[REDACTED]".into()),
            ("rust_extra_invalid_percent_escape_in_name_kept", "https://example.com/?%+1oken=a&%zz=b".into(), "https://example.com/?%+1oken=a&%zz=b".into()),
            ("rust_extra_empty", "".into(), "".into()),
            (
                "rust_extra_fallback_at_in_credential_query_value",
                "https://example.com:bad/path?token=part1@part2".into(),
                "https://[REDACTED]".into(),
            ),
            (
                "rust_extra_fallback_at_in_credential_fragment_value",
                "https://example.com:bad/path#access_token=part1@part2".into(),
                "https://[REDACTED]".into(),
            ),
            (
                "rust_extra_bearer_with_mixed_separators",
                "Bearer+ fake-token sent".into(),
                "[REDACTED] sent".into(),
            ),
        ];

        for (name, input, expected) in cases {
            assert_eq!(scrub_url_for_logs(&input), expected, "case: {name}");
        }
    }
}
