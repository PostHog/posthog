use std::borrow::Cow;
use std::sync::LazyLock;

use regex::{Captures, Regex};
use serde_json::Value;

mod fields;
mod writer;

pub use fields::ScrubbingFields;
pub use writer::{ScrubbingMakeWriter, ScrubbingWriter};

const REDACTED: &str = "[REDACTED]";
const MAX_DEPTH: usize = 6;
const MIN_TOKEN_LENGTH: usize = 16;

// These lists mirror `common/log-scrubbing/credentials.txt`. A test checks that they match it.
const EXPLICIT_NAMES: &[&str] = &[
    "token",
    "api_key",
    "personal_api_key",
    "access_token",
    "refresh_token",
    "id_token",
    "id_token_hint",
    "auth_token",
    "subject_token",
    "actor_token",
    "client_secret",
    "client_assertion",
    "code_verifier",
    "secret",
    "secret_key",
    "private_key",
    "signing_key",
    "password",
    "passwd",
    "passcode",
    "signature",
    "x-amz-signature",
    "x-amz-credential",
    "x-amz-security-token",
    "x-goog-signature",
    "x-goog-credential",
    "apikey",
    "api-key",
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "sessionid",
];

const CREDENTIAL_SUFFIXES: &[&str] = &[
    "secret",
    "secret_key",
    "secret_access_key",
    "private_key",
    "signing_key",
    "token",
    "password",
    "passwd",
    "passcode",
    "signature",
    "credential",
    "api_key",
    "api-key",
    "apikey",
];

// Each key prefix has the shortest key that counts as a credential after it. A short `sk-` or
// `AKIA` word is common in log text, so it stays.
const KEY_PREFIXES: &[(&str, usize)] = &[
    ("phs_", 1),
    ("phx_", 1),
    ("pha_", 1),
    ("phr_", 1),
    ("phh_", 1),
    ("phe_", 1),
    ("ghp_", 1),
    ("gho_", 1),
    ("ghu_", 1),
    ("ghs_", 1),
    ("ghr_", 1),
    ("github_pat_", 1),
    ("sk-ant-", 1),
    ("sk-", 16),
    ("sk_live_", 20),
    ("sk_test_", 20),
    ("rk_live_", 20),
    ("xoxb-", 1),
    ("xoxp-", 1),
    ("xoxa-", 1),
    ("AKIA", 16),
    ("ASIA", 16),
    ("eyJ", 20),
];

// These names are common words in log text, such as `code=200` or a cache `key`, so they count as
// credentials only as URL parameters, where they carry OAuth codes, API keys and signatures.
const AMBIGUOUS_NAMES: &[&str] = &["code", "key", "sig", "auth", "appid"];
const AUTH_SCHEMES: &[&str] = &["bearer", "basic", "token", "digest"];

const QUOTE: &str = r#"\s*(?:[bB]?\\?["']\s*)?"#;
const VALUE_END: &[char] = &['&', '#', '"', '\'', '<', '>', '\\', ',', ';'];
const PARAMETER_START: &str = "%3[Ff]|%26|%23";
// Any escape can be part of a name, as in `integration%2Faccess_token`, except the escaped `#`,
// `&`, `=` and `?` that end a name or start the next parameter.
const NAME_ESCAPE: &str =
    "%(?:[01][0-9A-Fa-f]|2[0-24578-9A-Fa-f]|3[0-9A-Ca-cEe]|[4-9A-Fa-f][0-9A-Fa-f])";

static ESCAPE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("%[0-9A-Fa-f]{2}").expect("the escape pattern is valid"));

static CREDENTIAL_NAME_SUFFIX: LazyLock<Regex> = LazyLock::new(|| {
    let suffixes: Vec<String> = CREDENTIAL_SUFFIXES
        .iter()
        .map(|s| regex::escape(s))
        .collect();
    Regex::new(&format!("[_.-](?:{})$", suffixes.join("|")))
        .expect("the credential name suffix pattern is valid")
});

// A session replay id is a UUID, which on-call needs to find the recording. A Django session key
// is never a UUID.
static REPLAY_SESSION_ID: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$")
        .expect("the replay session id pattern is valid")
});

// A public project token, or a masked hint of a key, tells on-call which team wrote a log line.
static PUBLIC_TOKEN_FORMS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:phc_[A-Za-z0-9]+|[A-Za-z0-9_-]{4}\.\.\.[A-Za-z0-9_-]{4}|\*{8})$")
        .expect("the public token pattern is valid")
});

static USER_INFO: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?-u:\b)([A-Za-z][A-Za-z0-9+.-]{0,31}:\\?/\\?/)(?:\\[^\s/?#]|[^\s/?#"\\])*@"#)
        .expect("the user info pattern is valid")
});

static ASSIGNMENT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r"(?P<lead>{PARAMETER_START}|^|[^A-Za-z0-9_%]){}",
        assignment_pattern()
    ))
    .expect("the assignment pattern is valid")
});

static ASSIGNMENT_AT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!("^{}", assignment_pattern()))
        .expect("the anchored assignment pattern is valid")
});

fn assignment_pattern() -> String {
    format!(
        r"(?P<name>(?:[A-Za-z0-9_.-]|{NAME_ESCAPE}){{1,49}})(?P<separator>{QUOTE}(?:[=:]|%3[Dd]){QUOTE})(?P<scheme>(?i:{schemes})\s+)?",
        schemes = AUTH_SCHEMES.join("|")
    )
}
static BEARER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?-u:\b)(?i:bearer)(?:\s+|%20|\+)").expect("the bearer pattern is valid")
});

static TOKEN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:[A-Za-z0-9._~+/=-]|%[0-9A-Fa-f]{2})*").expect("the token pattern is valid")
});

// The longest prefix comes first, so `sk-ant-` is tried before `sk-`.
static KEY_PREFIX: LazyLock<Regex> = LazyLock::new(|| {
    let mut prefixes: Vec<&str> = KEY_PREFIXES.iter().map(|&(prefix, _)| prefix).collect();
    prefixes.sort_by_key(|prefix| std::cmp::Reverse(prefix.len()));
    let prefixes: Vec<String> = prefixes.into_iter().map(regex::escape).collect();
    Regex::new(&format!(
        r"(?P<lead>%[0-9A-Fa-f]{{2}}|^|[^A-Za-z0-9_])(?P<prefix>{})(?P<key>[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)",
        prefixes.join("|")
    ))
    .expect("the key prefix pattern is valid")
});

pub fn scrub_log_text(text: &str) -> String {
    let mut text = Cow::Borrowed(text);
    if text.contains(":/") || text.contains(":\\/") {
        text = Cow::Owned(USER_INFO.replace_all(&text, "$1").into_owned());
    }
    if text.contains(['=', ':']) || text.contains("%3") {
        text = Cow::Owned(rewrite(&text, &ASSIGNMENT, assignment).into_owned());
    }
    if text.to_ascii_lowercase().contains("bearer") {
        text = Cow::Owned(rewrite(&text, &BEARER, bearer).into_owned());
    }
    text = Cow::Owned(rewrite(&text, &KEY_PREFIX, key_prefix).into_owned());
    text.into_owned()
}

pub fn scrub_value(key: &str, value: Value) -> Value {
    walk(key, value, 0)
}

pub fn is_credential_name(name: &str) -> bool {
    is_decoded_credential_name(&percent_decode(name).to_ascii_lowercase())
}

fn is_decoded_credential_name(name: &str) -> bool {
    EXPLICIT_NAMES.contains(&name) || CREDENTIAL_NAME_SUFFIX.is_match(name)
}

// Some values under a credential name cannot be a credential: a public project token under
// `token`, a replay UUID under `sessionid`, and a null or boolean value.
fn cannot_hold_credential(name: &str, value: &Value) -> bool {
    match value {
        Value::String(text) => keeps_credential_text(name, text),
        Value::Null | Value::Bool(_) => true,
        _ => false,
    }
}

fn keeps_credential_text(name: &str, text: &str) -> bool {
    let name = name.to_ascii_lowercase();
    (matches!(name.as_str(), "token" | "api_token") && PUBLIC_TOKEN_FORMS.is_match(text))
        || (name == "sessionid" && REPLAY_SESSION_ID.is_match(text))
}

fn walk(key: &str, value: Value, depth: usize) -> Value {
    if depth > MAX_DEPTH {
        return Value::String(REDACTED.to_owned());
    }
    if is_credential_name(key) {
        return if cannot_hold_credential(key, &value) {
            value
        } else {
            Value::String(REDACTED.to_owned())
        };
    }
    match value {
        Value::String(text) => Value::String(scrub_log_text(&text)),
        Value::Array(items) => items
            .into_iter()
            .map(|item| walk("", item, depth + 1))
            .collect(),
        Value::Object(fields) => fields
            .into_iter()
            .map(|(key, value)| {
                let value = walk(&key, value, depth + 1);
                (scrub_log_text(&key), value)
            })
            .collect(),
        scalar => scalar,
    }
}

fn rewrite<'a>(
    text: &'a str,
    pattern: &Regex,
    decide: impl Fn(&str, &Captures) -> Result<(usize, String), usize>,
) -> Cow<'a, str> {
    let mut output = String::new();
    let mut kept = 0;
    let mut from = 0;
    let mut changed = false;
    while let Some(found) = pattern.captures_at(text, from) {
        let whole = found.get(0).expect("a match has a whole group");
        match decide(text, &found) {
            Ok((end, replacement)) => {
                output.push_str(&text[kept..whole.start()]);
                output.push_str(&replacement);
                kept = end;
                from = end;
                changed = true;
            }
            Err(resume) => from = resume,
        }
    }
    if !changed {
        return Cow::Borrowed(text);
    }
    output.push_str(&text[kept..]);
    Cow::Owned(output)
}

fn assignment(text: &str, found: &Captures) -> Result<(usize, String), usize> {
    let name = found.name("name").expect("the name group is set");
    let separator = found.name("separator").expect("the separator group is set");
    let lead = &found["lead"];
    let full = percent_decode(name.as_str()).to_ascii_lowercase();
    let full_len = full.len();
    let ambiguous = AMBIGUOUS_NAMES.contains(&full.as_str())
        && (matches!(lead, "?" | "&" | "#" | ";") || lead.starts_with('%'))
        && (separator.as_str() == "=" || separator.as_str().eq_ignore_ascii_case("%3d"));
    let decoded = if ambiguous || is_decoded_credential_name(&full) {
        full
    } else {
        credential_suffix(name.as_str()).ok_or(name.end())?
    };
    let schemed = matches!(decoded.as_str(), "authorization" | "proxy-authorization");
    let (value_start, kept_end) = match found.name("scheme") {
        // An `authorization` value keeps its scheme word, such as `Bearer`, so the log still shows
        // which scheme a request used. The scheme is not secret.
        Some(scheme) if !ambiguous && schemed => (scheme.end(), scheme.end()),
        Some(scheme) if !ambiguous => (scheme.end(), scheme.start()),
        _ => (separator.end(), separator.end()),
    };
    let mut end = value_end(text, value_start);
    if end == value_start {
        return Err(name.end());
    }
    // A sentence can end right after the id, so trailing punctuation does not count against it.
    if decoded == "sessionid"
        && REPLAY_SESSION_ID.is_match(text[value_start..end].trim_end_matches(['.', ':', ')', ']']))
    {
        return Err(name.end());
    }
    if schemed && found.name("scheme").is_none() {
        end = second_word_end(text, end);
    } else if matches!(decoded.as_str(), "cookie" | "set-cookie")
        && !is_url_parameter(lead, separator.as_str(), decoded.len() < full_len)
    {
        end = cookie_end(text, end);
    }
    let kept = &text[name.start()..kept_end];
    Ok((end, format!("{lead}{kept}{REDACTED}")))
}

// In a URL, a `;` after a cookie value starts the next parameter, not another cookie. A header
// name takes `:`, not `=`. A suffix name starts after `-` or `.`, so it is never a parameter.
fn is_url_parameter(lead: &str, separator: &str, is_suffix: bool) -> bool {
    let starts_parameter = matches!(lead, "?" | "&" | "#" | ";")
        || ["%3f", "%26", "%23"]
            .iter()
            .any(|start| lead.eq_ignore_ascii_case(start));
    !is_suffix
        && starts_parameter
        && (separator.contains('=') || separator.to_ascii_lowercase().contains("%3d"))
}

// A cookie header holds several cookies, so the rest of the first value and the pairs after it
// go too. A cookie value takes each character that RFC 6265 allows. A `'` before a space,
// punctuation or the end closes a quoted log string, so it ends the value. A value can be
// quoted, or quoted with JSON escapes.
fn cookie_end(text: &str, from: usize) -> usize {
    let end = cookie_pairs_end(text, from);
    open_pair_start(text, from, end).unwrap_or(end)
}

// A space can stop the last pair before its value ends, as in `authorization=Basic <credential>`.
// When that pair has an empty value, a scheme word or an authorization name, the assignment scan
// reads it again.
fn open_pair_start(text: &str, from: usize, end: usize) -> Option<usize> {
    if !text[end..].starts_with(char::is_whitespace) {
        return None;
    }
    let separator = from + text[from..end].rfind(';')?;
    let (name, value) = text[separator + 1..end]
        .trim_start_matches([' ', '\t'])
        .split_once('=')?;
    let name = percent_decode(name).to_ascii_lowercase();
    if !value.is_empty()
        && !AUTH_SCHEMES.contains(&value.to_ascii_lowercase().as_str())
        && !matches!(name.as_str(), "authorization" | "proxy-authorization")
    {
        return None;
    }
    Some(
        from + text[from..separator]
            .trim_end_matches([';', ' ', '\t'])
            .len(),
    )
}

fn cookie_pairs_end(text: &str, from: usize) -> usize {
    let bytes = text.as_bytes();
    let mut at = from;
    if at > 0 && bytes[at - 1] == b'=' {
        at = quoted_cookie_end(bytes, at).unwrap_or_else(|| open_quote_end(text, at));
    }
    at = cookie_value_end(text, at);
    loop {
        let mut next = at;
        while bytes.get(next) == Some(&b';') {
            next = skip_while(text, next + 1, |ch| ch == ' ' || ch == '\t');
        }
        if next == at {
            return at;
        }
        let name_start = next;
        next = skip_while(text, next, |ch| {
            !ch.is_whitespace() && !matches!(ch, ';' | '=' | ',' | '"' | '\'' | '<' | '>' | '\\')
        });
        if next == name_start || bytes.get(next) != Some(&b'=') {
            return at;
        }
        next += 1;
        next = quoted_cookie_end(bytes, next).unwrap_or_else(|| open_quote_end(text, next));
        at = cookie_value_end(text, next);
    }
}

fn cookie_value_end(text: &str, from: usize) -> usize {
    let mut chars = text[from..].char_indices().peekable();
    while let Some((offset, ch)) = chars.next() {
        let closes_quote = ch == '\''
            && chars.peek().is_none_or(|&(_, after)| {
                after.is_whitespace() || matches!(after, ',' | ';' | ':' | ')' | ']' | '}')
            });
        if closes_quote || ch.is_whitespace() || matches!(ch, ';' | ',' | '"' | '\\') {
            return from + offset;
        }
    }
    text.len()
}

// A quote that does not close, as in a cut header, counts as part of the value when a value
// character follows it.
fn open_quote_end(text: &str, from: usize) -> usize {
    let bytes = text.as_bytes();
    let after = match bytes.get(from..from + 2) {
        Some(b"\\\"") => from + 2,
        _ if bytes.get(from) == Some(&b'"') => from + 1,
        _ => return from,
    };
    if cookie_value_end(text, after) > after {
        after
    } else {
        from
    }
}

fn quoted_cookie_end(bytes: &[u8], from: usize) -> Option<usize> {
    let (open, close): (&[u8], &[u8]) = match bytes.get(from) {
        Some(b'"') => (b"\"", b"\""),
        Some(b'\\') => (b"\\\"", b"\\\""),
        _ => return None,
    };
    if !bytes[from..].starts_with(open) {
        return None;
    }
    let inner = from + open.len();
    let inner_end = inner
        + bytes[inner..]
            .iter()
            .position(|&byte| {
                matches!(byte, b'"' | b';' | b',' | b'\\') || byte.is_ascii_whitespace()
            })
            .unwrap_or(bytes.len() - inner);
    bytes[inner_end..]
        .starts_with(close)
        .then_some(inner_end + close.len())
}

fn skip_while(text: &str, from: usize, keep: impl Fn(char) -> bool) -> usize {
    text[from..]
        .find(|ch: char| !keep(ch))
        .map_or(text.len(), |offset| from + offset)
}

fn key_prefix(_text: &str, found: &Captures) -> Result<(usize, String), usize> {
    let whole = found.get(0).expect("a match has a whole group");
    let prefix = &found["prefix"];
    let minimum = KEY_PREFIXES
        .iter()
        .find(|&&(known, _)| known == prefix)
        .map_or(usize::MAX, |&(_, length)| length);
    if found["key"].len() < minimum {
        return Err(whole.end());
    }
    Ok((whole.end(), format!("{}{REDACTED}", &found["lead"])))
}

fn credential_suffix(name: &str) -> Option<String> {
    name.char_indices()
        .skip(1)
        .filter(|&(at, ch)| {
            ch.is_ascii_alphabetic() && matches!(name.as_bytes()[at - 1], b'-' | b'.')
        })
        .map(|(at, _)| percent_decode(&name[at..]).to_ascii_lowercase())
        .find(|suffix| is_decoded_credential_name(suffix))
}

fn bearer(text: &str, found: &Captures) -> Result<(usize, String), usize> {
    let scheme = found.get(0).expect("a match has a whole group");
    let end = token_end(text, scheme.end());
    let token = &text[scheme.end()..end];
    if token.len() < MIN_TOKEN_LENGTH {
        return Err(scheme.end());
    }
    if !looks_like_token(token) {
        return Err(end);
    }
    Ok((end, format!("{}{REDACTED}", scheme.as_str())))
}

fn value_end(text: &str, start: usize) -> usize {
    text[start..]
        .find(|c: char| c.is_whitespace() || VALUE_END.contains(&c))
        .map_or(text.len(), |offset| start + offset)
}

fn second_word_end(text: &str, start: usize) -> usize {
    let rest = &text[start..];
    let word_start = start + rest.len() - rest.trim_start_matches([' ', '\t']).len();
    let end = value_end(text, word_start);
    let word = &text[word_start..end];
    let is_scheme = AUTH_SCHEMES
        .iter()
        .any(|scheme| word.eq_ignore_ascii_case(scheme));
    let assigns_credential = is_scheme
        || ASSIGNMENT_AT
            .captures(&text[word_start..])
            .is_some_and(|found| is_credential_name(&found["name"]));
    if word_start > start && end > word_start && !assigns_credential {
        end
    } else {
        start
    }
}

fn token_end(text: &str, start: usize) -> usize {
    start + TOKEN.find(&text[start..]).map_or(0, |token| token.end())
}

fn looks_like_token(token: &str) -> bool {
    let decoded = percent_decode(token);
    let has_digit = decoded.bytes().any(|byte| byte.is_ascii_digit());
    let mixed_case = decoded.bytes().any(|byte| byte.is_ascii_lowercase())
        && decoded
            .bytes()
            .skip(1)
            .any(|byte| byte.is_ascii_uppercase());
    has_digit || mixed_case
}

fn percent_decode(text: &str) -> Cow<'_, str> {
    if !text.contains('%') {
        return Cow::Borrowed(text);
    }
    ESCAPE.replace_all(text, |escape: &Captures| {
        let byte = u8::from_str_radix(&escape[0][1..], 16).expect("an escape holds two hex digits");
        char::from(byte).to_string()
    })
}
