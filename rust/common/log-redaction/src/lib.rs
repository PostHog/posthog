//! Keeps credentials out of URLs that a service writes to a log line.

use std::borrow::Cow;
use std::sync::LazyLock;

use regex::Regex;

const REDACTED: &str = "[REDACTED]";

const CREDENTIAL_PARAMS: &[&str] = &[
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
];

// `phc_` is a public project token, so the PostHog class leaves out `c`. The leading `\b` keeps
// words such as `graphs_` and `task-` from matching.
static SECRET_VALUE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i:\bbearer(?:\s|%20|\+)+[A-Za-z0-9\-._~+/]+=*)",
        r"|\bph[sxarhe]_[A-Za-z0-9]+",
        r"|\bgh[pousr]_[A-Za-z0-9]+",
        r"|\bsk-ant-[A-Za-z0-9_-]+",
        r"|\bsk-[A-Za-z0-9_-]{16,}",
        r"|\bxox[bpa]-[A-Za-z0-9-]+",
    ))
    .expect("SECRET_VALUE is a valid pattern")
});

/// Returns `input` without user info, without the fragment, with the value of each credential
/// query parameter replaced, and with known secret shapes replaced anywhere in the rest.
///
/// It works on the raw string and never re-encodes it, so everything it does not redact stays
/// byte for byte as it came in. It does not panic on any input.
pub fn scrub_url_for_logs(input: &str) -> String {
    let without_user_info = strip_user_info(input);
    let without_fragment = match without_user_info.find('#') {
        Some(hash) => &without_user_info[..hash],
        None => &without_user_info,
    };
    let with_query_redacted = redact_credential_params(without_fragment);
    SECRET_VALUE
        .replace_all(&with_query_redacted, REDACTED)
        .into_owned()
}

fn strip_user_info(input: &str) -> Cow<'_, str> {
    let authority_start = authority_start(input);
    let rest = &input[authority_start..];
    let authority_end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let authority = &rest[..authority_end];

    let cut = match authority.rfind('@') {
        Some(at) => Some(at + 1),
        // An unencoded `?` or `#` in a password ends the authority early, so the host part is
        // not a valid host. The `@` after it still marks where the user info ends.
        None if !is_valid_host_port(authority) => {
            let up_to_path = &rest[..rest.find('/').unwrap_or(rest.len())];
            up_to_path.rfind('@').map(|at| at + 1)
        }
        None => None,
    };

    match cut {
        Some(cut) => Cow::Owned(format!("{}{}", &input[..authority_start], &rest[cut..])),
        None => Cow::Borrowed(input),
    }
}

fn authority_start(input: &str) -> usize {
    if input.starts_with("//") {
        return 2;
    }
    match input.find("://") {
        Some(colon) if is_scheme(&input[..colon]) => colon + 3,
        _ => 0,
    }
}

fn is_scheme(candidate: &str) -> bool {
    let mut chars = candidate.chars();
    chars.next().is_some_and(|c| c.is_ascii_alphabetic())
        && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
}

fn is_valid_host_port(authority: &str) -> bool {
    let (host, port) = if let Some(after_bracket) = authority.strip_prefix('[') {
        match after_bracket.find(']') {
            Some(close) => ("", &after_bracket[close + 1..]),
            None => return false,
        }
    } else {
        match authority.rfind(':') {
            Some(colon) => (&authority[..colon], &authority[colon..]),
            None => (authority, ""),
        }
    };
    let host_ok = host
        .chars()
        .all(|c| c.is_alphanumeric() || matches!(c, '.' | '-' | '_' | '~' | '%'));
    let port_ok = port.is_empty()
        || port
            .strip_prefix(':')
            .is_some_and(|digits| digits.chars().all(|c| c.is_ascii_digit()));
    host_ok && port_ok
}

fn redact_credential_params(url: &str) -> String {
    let Some(question) = url.find('?') else {
        return url.to_owned();
    };
    let mut out = String::with_capacity(url.len());
    out.push_str(&url[..=question]);
    for (index, pair) in url[question + 1..].split('&').enumerate() {
        if index > 0 {
            out.push('&');
        }
        match pair.split_once('=') {
            Some((name, _)) if is_credential_param(name) => {
                out.push_str(name);
                out.push('=');
                out.push_str(REDACTED);
            }
            _ => out.push_str(pair),
        }
    }
    out
}

fn is_credential_param(name: &str) -> bool {
    CREDENTIAL_PARAMS
        .iter()
        .any(|credential| credential.eq_ignore_ascii_case(name))
}

#[cfg(test)]
mod tests {
    use super::scrub_url_for_logs;

    #[test]
    fn scrubs_credentials_and_keeps_the_rest() {
        let long_unicode_path = format!(
            "https://example.com/{}?q=%C3%BC%20x&lang=日本",
            "überstraße/日本語/".repeat(500)
        );
        let cases: Vec<(&str, String, String)> = vec![
            ("empty", "".into(), "".into()),
            (
                "user info",
                "https://alice:hunter2@example.com/path".into(),
                "https://example.com/path".into(),
            ),
            (
                "scheme-relative user info",
                "//alice:pw@example.com/x".into(),
                "//example.com/x".into(),
            ),
            (
                "question mark in password",
                "https://alice:pa?ss@example.com/x".into(),
                "https://example.com/x".into(),
            ),
            (
                "hash in password",
                "https://alice:pa#ss@example.com/x".into(),
                "https://example.com/x".into(),
            ),
            (
                "user info without a scheme",
                "alice:pw@db.example.com:5432/app".into(),
                "db.example.com:5432/app".into(),
            ),
            (
                "at sign in a query value keeps the host",
                "https://example.com?email=a@example.org".into(),
                "https://example.com?email=a@example.org".into(),
            ),
            (
                "fragment",
                "https://example.com/cb#access_token=abc".into(),
                "https://example.com/cb".into(),
            ),
            (
                "every credential param, mixed case",
                "https://example.com/cb?Token=a&API_KEY=a&Personal_Api_Key=a&access_TOKEN=a\
                 &Refresh_Token=a&ID_TOKEN=a&Client_Secret=a&SECRET=a&Password=a&PassWD=a\
                 &Code=a&Signature=a&X-Amz-Signature=a&X-Amz-Credential=a&X-Amz-Security-Token=a"
                    .into(),
                "https://example.com/cb?Token=[REDACTED]&API_KEY=[REDACTED]\
                 &Personal_Api_Key=[REDACTED]&access_TOKEN=[REDACTED]&Refresh_Token=[REDACTED]\
                 &ID_TOKEN=[REDACTED]&Client_Secret=[REDACTED]&SECRET=[REDACTED]\
                 &Password=[REDACTED]&PassWD=[REDACTED]&Code=[REDACTED]&Signature=[REDACTED]\
                 &X-Amz-Signature=[REDACTED]&X-Amz-Credential=[REDACTED]\
                 &X-Amz-Security-Token=[REDACTED]"
                    .into(),
            ),
            (
                "unrelated params kept in order and spelling",
                "https://example.com/p?b=2&a=1&utm_source=News%20Letter&token=s3cr3t&flag&Z=%2F"
                    .into(),
                "https://example.com/p?b=2&a=1&utm_source=News%20Letter&token=[REDACTED]&flag&Z=%2F"
                    .into(),
            ),
            (
                "public project token kept",
                "https://example.com/decide?api=phc_AbcDef123".into(),
                "https://example.com/decide?api=phc_AbcDef123".into(),
            ),
            (
                "personal api key in path",
                "https://example.com/keys/phx_AbcDef123/use".into(),
                "https://example.com/keys/[REDACTED]/use".into(),
            ),
            (
                "secret key shapes in query values",
                "https://example.com/x?a=phs_Abc1&b=pha_Abc1&c=phr_Abc1&d=phh_Abc1&e=phe_Abc1"
                    .into(),
                "https://example.com/x?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]\
                 &e=[REDACTED]"
                    .into(),
            ),
            (
                "word ending in ph_ kept",
                "https://example.com/graphs_overview/task-abcdefghijklmnopqrst".into(),
                "https://example.com/graphs_overview/task-abcdefghijklmnopqrst".into(),
            ),
            (
                "bearer token",
                "https://example.com/proxy?auth=bearer%20abc.def-ghi_jkl=&next=1".into(),
                "https://example.com/proxy?auth=[REDACTED]&next=1".into(),
            ),
            (
                "openai and anthropic keys",
                "https://example.com/llm/sk-abcdefghij0123456789/sk-ant-api03-Abc_def-123".into(),
                "https://example.com/llm/[REDACTED]/[REDACTED]".into(),
            ),
            (
                "short sk- kept",
                "https://example.com/sk-short".into(),
                "https://example.com/sk-short".into(),
            ),
            (
                "github tokens",
                "https://example.com/?a=ghp_Abc123&b=gho_Abc123&c=ghu_Abc123&d=ghs_Abc123&e=ghr_Abc123"
                    .into(),
                "https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]\
                 &e=[REDACTED]"
                    .into(),
            ),
            (
                "slack tokens",
                "https://hooks.example.com/xoxb-123-456-AbcDef/xoxp-1-a/xoxa-2-b".into(),
                "https://hooks.example.com/[REDACTED]/[REDACTED]/[REDACTED]".into(),
            ),
            (
                "long unicode path unchanged",
                long_unicode_path.clone(),
                long_unicode_path,
            ),
        ];

        for (name, input, expected) in cases {
            assert_eq!(scrub_url_for_logs(&input), expected, "case: {name}");
        }
    }
}
