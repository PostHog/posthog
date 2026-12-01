use std::borrow::Cow;
use std::sync::LazyLock;

use regex::{Captures, Regex};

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
    "x-goog-signature",
    "x-goog-credential",
    "sig",
];

const SPECIAL_SCHEMES: &[&str] = &["http", "https", "ws", "wss", "ftp"];

const START_OR_SEPARATOR: &str = r"^|[^A-Za-z0-9_]|%[0-9A-Fa-f]{2}";
const BEARER_TOKEN: &str = r"(?i:bearer(?:\s|%20|\+)+[A-Za-z0-9\-._~+/%]+=*)";
const POSTHOG_SECRET_KEY_NOT_PHC: &str = r"ph[sxarhe]_[A-Za-z0-9]+";
const GITHUB_TOKEN: &str =
    r"ghs_[A-Za-z0-9]+_[A-Za-z0-9_.\-]+|gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+";
const ANTHROPIC_KEY: &str = r"sk-ant-[A-Za-z0-9_-]+";
const OPENAI_KEY: &str = r"sk-[A-Za-z0-9_-]{16,}";
const SLACK_TOKEN: &str = r"xox[bpa]-[A-Za-z0-9-]+|xapp-[A-Za-z0-9-]+";

static SECRET_VALUE: LazyLock<Regex> = LazyLock::new(|| {
    let alternatives = [
        BEARER_TOKEN,
        POSTHOG_SECRET_KEY_NOT_PHC,
        GITHUB_TOKEN,
        ANTHROPIC_KEY,
        OPENAI_KEY,
        SLACK_TOKEN,
    ]
    .join("|");
    Regex::new(&format!(
        "(?P<before>{START_OR_SEPARATOR})(?:{alternatives})"
    ))
    .expect("the secret value patterns are valid")
});

pub fn scrub_url_for_logs(input: &str) -> String {
    let without_user_info = strip_user_info(input);
    let without_fragment = match without_user_info.find('#') {
        Some(hash) => &without_user_info[..hash],
        None => &without_user_info,
    };
    let with_query_redacted = redact_credential_params(without_fragment);
    SECRET_VALUE
        .replace_all(&with_query_redacted, |found: &Captures| {
            format!("{}{REDACTED}", &found["before"])
        })
        .into_owned()
}

enum UserInfo {
    Absent,
    EndsAt(usize),
    Unclear(usize),
}

fn strip_user_info(input: &str) -> Cow<'_, str> {
    let (scheme, rest) = input.split_at(authority_start(input));
    match find_user_info(rest) {
        UserInfo::Absent => Cow::Borrowed(input),
        UserInfo::EndsAt(end) => Cow::Owned(format!("{scheme}{}", &rest[end..])),
        UserInfo::Unclear(end)
            if rest[..end].contains('#') || sits_in_credential_value(rest, end) =>
        {
            Cow::Owned(format!("{scheme}{REDACTED}"))
        }
        UserInfo::Unclear(end) => Cow::Owned(format!("{scheme}{}", &rest[end..])),
    }
}

fn find_user_info(rest: &str) -> UserInfo {
    let authority_end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let authority = &rest[..authority_end];
    if let Some(at) = authority.rfind('@') {
        return UserInfo::EndsAt(at + 1);
    }
    let search_end = if !is_valid_host_port(authority) {
        rest.len()
    } else if has_port(authority) && rest[authority_end..].starts_with(['?', '#']) {
        first_segment_end(rest, authority_end)
    } else {
        return UserInfo::Absent;
    };
    let searched = &rest[..search_end];
    let query_or_fragment = searched.find(['?', '#']).unwrap_or(searched.len());
    if let Some(at) = searched[..query_or_fragment].rfind('@') {
        return UserInfo::EndsAt(at + 1);
    }
    match searched.rfind('@') {
        Some(at) => UserInfo::Unclear(at + 1),
        None => UserInfo::Absent,
    }
}

fn sits_in_credential_value(url: &str, position: usize) -> bool {
    let Some(question) = url.find('?') else {
        return false;
    };
    let mut pair_start = question + 1;
    for pair in url[pair_start..].split('&') {
        let pair_end = pair_start + pair.len();
        if let Some((name, _)) = pair.split_once('=') {
            let value_start = pair_start + name.len() + 1;
            if value_start < position && position <= pair_end && is_credential_param(name) {
                return true;
            }
        }
        pair_start = pair_end + 1;
    }
    false
}

fn first_segment_end(rest: &str, authority_end: usize) -> usize {
    rest.get(authority_end + 1..)
        .and_then(|tail| tail.find('/'))
        .map_or(rest.len(), |slash| authority_end + 1 + slash)
}

fn authority_start(input: &str) -> usize {
    if input.starts_with("//") {
        return 2;
    }
    let Some(colon) = input.find(':').filter(|&colon| is_scheme(&input[..colon])) else {
        return 0;
    };
    let after_colon = &input[colon + 1..];
    let is_special = SPECIAL_SCHEMES
        .iter()
        .any(|special| special.eq_ignore_ascii_case(&input[..colon]));
    if is_special {
        let slashes = after_colon.len() - after_colon.trim_start_matches(['/', '\\']).len();
        colon + 1 + slashes
    } else if after_colon.starts_with("//") {
        colon + 3
    } else {
        0
    }
}

fn is_scheme(candidate: &str) -> bool {
    let mut chars = candidate.chars();
    chars.next().is_some_and(|c| c.is_ascii_alphabetic())
        && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
}

fn has_port(authority: &str) -> bool {
    authority
        .rsplit_once(':')
        .is_some_and(|(_, port)| port.chars().all(|c| c.is_ascii_digit()))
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

fn is_credential_param(raw_name: &str) -> bool {
    let name = percent_decode(raw_name);
    CREDENTIAL_PARAMS
        .iter()
        .any(|credential| credential.eq_ignore_ascii_case(&name))
}

fn percent_decode(raw: &str) -> Cow<'_, str> {
    if !raw.contains('%') {
        return Cow::Borrowed(raw);
    }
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
        match escaped {
            Some(byte) => {
                decoded.push(byte);
                index += 3;
            }
            None => {
                decoded.push(bytes[index]);
                index += 1;
            }
        }
    }
    Cow::Owned(String::from_utf8_lossy(&decoded).into_owned())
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
                "hash in password redacts everything after the scheme",
                "https://alice:pa#ss@example.com/x".into(),
                "https://[REDACTED]".into(),
            ),
            (
                "slash in password",
                "postgres://alice:ab/cd@db.example.com/app".into(),
                "postgres://db.example.com/app".into(),
            ),
            (
                "digits then question mark in password",
                "https://alice:1234?x@example.com/".into(),
                "https://example.com/".into(),
            ),
            (
                "digits then hash in password redacts everything after the scheme",
                "redis://default:1234#x@cache.example.com:6379".into(),
                "redis://[REDACTED]".into(),
            ),
            (
                "at sign in a later path segment keeps the host and port",
                "https://example.com:8443/users/a@example.org".into(),
                "https://example.com:8443/users/a@example.org".into(),
            ),
            (
                "at sign in a credential value after a port redacts everything after the scheme",
                "https://example.com:8443?token=left@right&password=second".into(),
                "https://[REDACTED]".into(),
            ),
            (
                "at sign in a fragment after a port redacts everything after the scheme",
                "https://example.com:8443#note@fragment-text".into(),
                "https://[REDACTED]".into(),
            ),
            (
                "at sign in a fragment after a path keeps the host and drops the fragment",
                "https://example.com:8443/#note@fragment-text".into(),
                "https://example.com:8443/".into(),
            ),
            (
                "at sign in the first path segment after a port keeps the host",
                "https://example.com:8443/users@example.org/members".into(),
                "https://example.com:8443/users@example.org/members".into(),
            ),
            (
                "at sign in a credential value after a slash in the password",
                "postgres://alice:pa/ss@db.example.com/app?token=left@right".into(),
                "postgres://db.example.com/app?token=[REDACTED]".into(),
            ),
            (
                "special scheme with one slash",
                "https:/alice:pw@example.com/x".into(),
                "https:/example.com/x".into(),
            ),
            (
                "special scheme with three slashes",
                "HTTPS:///alice:pw@example.com/x".into(),
                "HTTPS:///example.com/x".into(),
            ),
            (
                "empty password before a question mark",
                "https://alice:?pw@example.com/".into(),
                "https://example.com/".into(),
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
                 &Code=a&Signature=a&X-Amz-Signature=a&X-Amz-Credential=a&X-Amz-Security-Token=a\
                 &X-Goog-Signature=a&X-Goog-Credential=a&Sig=a&sign=a"
                    .into(),
                "https://example.com/cb?Token=[REDACTED]&API_KEY=[REDACTED]\
                 &Personal_Api_Key=[REDACTED]&access_TOKEN=[REDACTED]&Refresh_Token=[REDACTED]\
                 &ID_TOKEN=[REDACTED]&Client_Secret=[REDACTED]&SECRET=[REDACTED]\
                 &Password=[REDACTED]&PassWD=[REDACTED]&Code=[REDACTED]&Signature=[REDACTED]\
                 &X-Amz-Signature=[REDACTED]&X-Amz-Credential=[REDACTED]\
                 &X-Amz-Security-Token=[REDACTED]&X-Goog-Signature=[REDACTED]\
                 &X-Goog-Credential=[REDACTED]&Sig=[REDACTED]&sign=a"
                    .into(),
            ),
            (
                "percent-encoded param names",
                "https://example.com/cb?%74oken=a&API%5FKEY=b&%zz=c".into(),
                "https://example.com/cb?%74oken=[REDACTED]&API%5FKEY=[REDACTED]&%zz=c".into(),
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
                "percent-encoded bearer token",
                "https://example.com/proxy?auth=Bearer%20abc%2Fdef%2Bghi%3D&next=1".into(),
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
                "https://example.com/?a=ghp_Abc123&b=gho_Abc123&c=ghu_Abc123&d=ghs_Abc123&e=ghr_Abc123\
                 &f=github_pat_11Abc_def"
                    .into(),
                "https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]\
                 &e=[REDACTED]&f=[REDACTED]"
                    .into(),
            ),
            (
                "stateless github installation token",
                "https://example.com/repos/ghs_12345_eyJhbGciOi.eyJzdWIiOi.c2ln-bmF0_dXJl/x".into(),
                "https://example.com/repos/[REDACTED]/x".into(),
            ),
            (
                "classic github token keeps the file extension after it",
                "https://example.com/ghp_Example123.json".into(),
                "https://example.com/[REDACTED].json".into(),
            ),
            (
                "slack app token",
                "https://example.com/?a=1&b=xapp-1-A0TEST-0000-abcdef".into(),
                "https://example.com/?a=1&b=[REDACTED]".into(),
            ),
            (
                "secret shapes after percent-encoded separators",
                "https://example.com/?next=%2Fkeys%2Fphx_TestOnly123&q=%20Bearer%20abc".into(),
                "https://example.com/?next=%2Fkeys%2F[REDACTED]&q=%20[REDACTED]".into(),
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
