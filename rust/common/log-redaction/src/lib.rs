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

// A short `sk-` or `AKIA` word is common in log text, so each prefix has a minimum key length.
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

// On-call needs the replay UUID to find a recording. A Django session key is never a UUID.
static REPLAY_SESSION_ID: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$")
        .expect("the replay session id pattern is valid")
});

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

static KEY_PREFIX: LazyLock<Regex> = LazyLock::new(|| {
    let mut prefixes: Vec<&str> = KEY_PREFIXES.iter().map(|&(prefix, _)| prefix).collect();
    prefixes.sort_by_key(|prefix| std::cmp::Reverse(prefix.len()));
    let prefixes: Vec<String> = prefixes.into_iter().map(regex::escape).collect();
    Regex::new(&format!(
        r"(?P<lead>%[0-9A-Fa-f]{{2}}|^|[^A-Za-z0-9_])(?P<prefix>{})(?P<key>[A-Za-z0-9_-]+(?:\.\.?[A-Za-z0-9_-]+)*)",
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
        let mut rewound_end = 0;
        let mut cut = None;
        text = Cow::Owned(
            rewrite(&text, &ASSIGNMENT, |text, found| {
                assignment(text, found, &mut rewound_end, &mut cut)
            })
            .into_owned(),
        );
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
    mut decide: impl FnMut(&str, &Captures) -> Result<(usize, String), usize>,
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

fn assignment(
    text: &str,
    found: &Captures,
    rewound_end: &mut usize,
    cut: &mut Option<(usize, usize)>,
) -> Result<(usize, String), usize> {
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
    if !matches!(decoded.as_str(), "cookie" | "set-cookie")
        && found.name("scheme").is_none()
        && ends_in_quote_gap(separator.as_str())
        && starts_credential_field(&text[value_start..end])
    {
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
        // A rewound span is not read again for each `cookie` inside it, so the scan stays linear.
        if cut.is_none_or(|(field, _)| field < value_start) {
            *cut = Some(next_credential_quote(text, value_start));
        }
        let quote = cut.map_or(text.len(), |(_, quote)| quote);
        let mut bound = (quote + 128).min(text.len());
        while !text.is_char_boundary(bound) {
            bound += 1;
        }
        let scanned = cookie_pairs_end(
            &text[..bound],
            end,
            text[..name.start()].ends_with('\'') && !text[name.end()..].starts_with('\''),
        )
        .min(quote);
        end = if value_start >= *rewound_end {
            open_pair_start(text, value_start, scanned).unwrap_or(scanned)
        } else {
            scanned
        };
        if end < scanned {
            *rewound_end = scanned;
        }
        if end == value_start {
            return Err(name.end());
        }
    }
    let kept = &text[name.start()..kept_end];
    Ok((end, format!("{lead}{kept}{REDACTED}")))
}

// In a URL, a `;` after a cookie value starts the next parameter, not another cookie.
fn is_url_parameter(lead: &str, separator: &str, is_suffix: bool) -> bool {
    let starts_parameter = matches!(lead, "?" | "&" | "#" | ";")
        || ["%3f", "%26", "%23"]
            .iter()
            .any(|start| lead.eq_ignore_ascii_case(start));
    !is_suffix
        && starts_parameter
        && (separator.contains('=') || separator.to_ascii_lowercase().contains("%3d"))
}

// A space cuts `authorization=Basic <credential>` or a quoted value short, so the assignment scan
// reads that pair again.
fn open_pair_start(text: &str, value_start: usize, end: usize) -> Option<usize> {
    if !text[end..].starts_with(char::is_whitespace) {
        return None;
    }
    let separator = text[value_start..end].rfind(';').map(|at| value_start + at);
    let pair_start = separator.map_or(value_start, |at| at + 1);
    let (name, value) = if separator.is_none() && text[..value_start].ends_with('=') {
        ("", &text[value_start..end])
    } else {
        text[pair_start..end]
            .trim_start_matches([' ', '\t'])
            .split_once('=')?
    };
    let name = percent_decode(name).to_ascii_lowercase();
    let cut_short = value.is_empty()
        || value == REDACTED
        || (value.starts_with(['"', '\'', '\\'])
            && !value
                .trim_start_matches('\\')
                .chars()
                .skip(1)
                .any(|ch| ch == '"'))
        || (AUTH_SCHEMES.contains(&value.to_ascii_lowercase().as_str())
            && !starts_field(&text[end..]))
        || matches!(name.as_str(), "authorization" | "proxy-authorization");
    if !cut_short {
        return None;
    }
    Some(separator.map_or(value_start, |at| {
        value_start
            + text[value_start..at]
                .trim_end_matches([';', ' ', '\t'])
                .len()
    }))
}

fn ends_in_quote_gap(separator: &str) -> bool {
    let trimmed = separator.trim_end();
    trimmed.len() < separator.len() && trimmed.ends_with(['"', '\''])
}

fn starts_credential_field(value: &str) -> bool {
    value.split_once([':', '=']).is_some_and(|(name, _)| {
        (1..=48).contains(&name.len())
            && name
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || "_.-".contains(c))
            && is_credential_name(name)
    })
}

fn starts_field(rest: &str) -> bool {
    let rest = rest.trim_start();
    let name = rest.len()
        - rest
            .trim_start_matches(|c: char| c.is_ascii_alphanumeric() || "_.-".contains(c))
            .len();
    name > 0 && rest[name..].starts_with([':', '='])
}

// A cookie header holds several cookies, so the pairs after the first value go too. A `'` before
// a space, punctuation, a field name or the end closes a quoted log string.
fn cookie_pairs_end(text: &str, from: usize, quoted: bool) -> usize {
    let bytes = text.as_bytes();
    let mut at = from;
    if at > 0 && bytes[at - 1] == b'=' {
        at = quoted_cookie_end(bytes, at).unwrap_or_else(|| open_quote_end(text, at, quoted));
    }
    at = cookie_value_end(text, at, quoted);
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
        next = quoted_cookie_end(bytes, next).unwrap_or_else(|| open_quote_end(text, next, quoted));
        at = cookie_value_end(text, next, quoted);
    }
}

fn cookie_value_end(text: &str, from: usize, quoted: bool) -> usize {
    let mut chars = text[from..].char_indices().peekable();
    while let Some((offset, ch)) = chars.next() {
        let closes_quote = ch == '\''
            && (chars.peek().is_none_or(|&(_, after)| {
                after.is_whitespace() || matches!(after, ',' | ';' | ':' | ')' | ']' | '}')
            }) || field_name(
                &text.as_bytes()[from + offset + 1..],
                if quoted { 1 } else { 9 },
                false,
            )
            .is_some());
        if closes_quote || ch.is_whitespace() || matches!(ch, ';' | ',' | '"' | '\\') {
            return from + offset;
        }
    }
    text.len()
}

fn field_name(rest: &[u8], unspaced_lead: usize, spaced_colon: bool) -> Option<(usize, usize)> {
    let lead = rest
        .iter()
        .take(9)
        .position(|&b| {
            b.is_ascii_alphanumeric()
                || b == b'_'
                || b.is_ascii_whitespace()
                || matches!(b, b';' | b',' | b'"' | b'\'')
        })
        .unwrap_or(9);
    if lead > 8 || !rest.get(lead).is_some_and(u8::is_ascii_alphabetic) {
        return None;
    }
    let name = rest[lead..]
        .iter()
        .take(49)
        .take_while(|&&b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
        .count();
    let gap = if spaced_colon {
        rest[lead + name..]
            .iter()
            .take_while(|&&b| matches!(b, b' ' | b'\t'))
            .count()
    } else {
        0
    };
    let colon = lead + name + gap;
    (name < 49
        && rest.get(colon) == Some(&b':')
        && (lead >= unspaced_lead || rest.get(colon + 1).is_some_and(u8::is_ascii_whitespace)))
    .then_some((lead, lead + name))
}

// Returns where the field and its quote start. The scan stops there, so later cookies reuse the result.
fn next_credential_quote(text: &str, from: usize) -> (usize, usize) {
    let bytes = text.as_bytes();
    (from..text.len())
        .find_map(|at| {
            if bytes[at] != b'\'' {
                return None;
            }
            let field = match quoted_string_start(text, at) {
                Some(open) => open,
                None => {
                    let before = text[..at].strip_suffix(REDACTED)?;
                    before
                        .ends_with(|c: char| c.is_whitespace() || matches!(c, '=' | ':'))
                        .then_some(before.len())?
                }
            };
            (field >= from
                && field_name(&bytes[at + 1..], 0, true).is_some_and(|(start, end)| {
                    is_credential_name(&text[at + 1 + start..at + 1 + end])
                }))
            .then_some((field, at))
        })
        .unwrap_or((text.len(), text.len()))
}

fn quoted_string_start(text: &str, end: usize) -> Option<usize> {
    let close = text[..end].strip_suffix('"')?;
    let (content, open) = match close.strip_suffix('\\') {
        Some(content) => (content, "\\\""),
        None => (close, "\""),
    };
    content
        .trim_end_matches(|c: char| !c.is_whitespace() && !matches!(c, '"' | ';' | ',' | '\\'))
        .strip_suffix(open)
        .filter(|before| opens_cookie_value(before))
        .map(str::len)
}

fn opens_cookie_value(before: &str) -> bool {
    let Some(name_end) = before.strip_suffix('=') else {
        return false;
    };
    let rest = name_end.trim_end_matches(|c: char| {
        !c.is_whitespace() && !matches!(c, ';' | '=' | ',' | '"' | '\'' | '<' | '>' | '\\')
    });
    rest.len() < name_end.len() && !(rest.ends_with("=\"") || rest.ends_with("=\\\""))
}

// A quote that never closes, as in a cut header, counts as part of the value.
fn open_quote_end(text: &str, from: usize, quoted: bool) -> usize {
    let bytes = text.as_bytes();
    let after = match bytes.get(from..from + 2) {
        Some(b"\\\"") => from + 2,
        _ if bytes.get(from) == Some(&b'"') => from + 1,
        _ => return from,
    };
    if cookie_value_end(text, after, quoted) > after {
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
    // A quoted value can hold spaces and Django's escapes, as in `"Acme\054 Inc."`.
    let mut at = from + open.len();
    loop {
        match bytes.get(at)? {
            b'\\'
                if open.len() == 1 && bytes.get(at + 1..at + 4)?.iter().all(u8::is_ascii_digit) =>
            {
                at += 4
            }
            b'\\' if open.len() == 1 && matches!(bytes.get(at + 1), Some(b'"' | b'\\')) => at += 2,
            b'"' | b'\\' | b';' | b',' | b'\r' | b'\n' => break,
            _ => at += 1,
        }
    }
    if !bytes[at..].starts_with(close) {
        return None;
    }
    let end = at + close.len();
    let ends_value = bytes.get(end).is_none_or(|&after| {
        after.is_ascii_whitespace() || matches!(after, b';' | b',' | b'"' | b'\'' | b'\\')
    });
    let run = bytes[end..]
        .iter()
        .take_while(|&&b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
        .count();
    let after = &bytes[end + run..];
    let unspaced = !bytes[from..at].iter().any(u8::is_ascii_whitespace)
        && after.first().is_none_or(|&b| match b {
            b';' | b',' => true,
            b if b.is_ascii_whitespace() => !matches!(
                after.iter().find(|b| !b.is_ascii_whitespace()),
                Some(b':' | b'=')
            ),
            _ => false,
        });
    (ends_value || unspaced).then_some(end)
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
