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

const EXPLICIT_NAMES: &[&str] = &[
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
    "signature",
    "x-amz-signature",
    "x-amz-credential",
    "x-amz-security-token",
    "x-goog-signature",
    "x-goog-credential",
    "apikey",
    "api-key",
    "authorization",
    "auth_token",
    "code_verifier",
    "client_assertion",
    "subject_token",
    "actor_token",
    "id_token_hint",
];

// These names are common words in log text, such as `code=200` or a cache `key`, so they count as
// credentials only as URL parameters, where they carry OAuth codes, API keys and signatures.
const AMBIGUOUS_NAMES: &[&str] = &["code", "key", "sig", "auth", "appid"];
const AUTH_SCHEMES: &[&str] = &["bearer", "basic", "token", "digest"];

const QUOTE: &str = r#"\s*(?:\\?["']\s*)?"#;
const VALUE_END: &[char] = &['&', '#', '"', '\'', '<', '>', '\\', ',', ';'];
const PARAMETER_START: &str = "%3[Ff]|%26|%23";
// Any escape can be part of a name, as in `integration%2Faccess_token`, except the escaped `#`,
// `&`, `=` and `?` that end a name or start the next parameter.
const NAME_ESCAPE: &str =
    "%(?:[01][0-9A-Fa-f]|2[0-24578-9A-Fa-f]|3[0-9A-Ca-cEe]|[4-9A-Fa-f][0-9A-Fa-f])";

static ESCAPE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("%[0-9A-Fa-f]{2}").expect("the escape pattern is valid"));

static CREDENTIAL_NAME_SUFFIX: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"[_.-](?:secret|token|password|passwd|signature|credential|api[_-]?key)$")
        .expect("the credential name suffix pattern is valid")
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
    Regex::new(r"(?P<lead>%[0-9A-Fa-f]{2}|^|[^A-Za-z0-9_])(?:ph[sxarhe]_[A-Za-z0-9]+|gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|sk-ant-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{16,}|xox[bpa]-[A-Za-z0-9-]+)")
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
    if text.contains(['_', '-']) {
        text = Cow::Owned(
            KEY_PREFIX
                .replace_all(&text, "${lead}[REDACTED]")
                .into_owned(),
        );
    }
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

fn walk(key: &str, value: Value, depth: usize) -> Value {
    if depth > MAX_DEPTH || is_credential_name(key) {
        return Value::String(REDACTED.to_owned());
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
    let ambiguous = AMBIGUOUS_NAMES.contains(&full.as_str())
        && (matches!(lead, "?" | "&" | "#" | ";") || lead.starts_with('%'))
        && (separator.as_str() == "=" || separator.as_str().eq_ignore_ascii_case("%3d"));
    let decoded = if ambiguous || is_decoded_credential_name(&full) {
        full
    } else {
        credential_suffix(name.as_str()).ok_or(name.end())?
    };
    let (value_start, kept_end) = match found.name("scheme") {
        // An `authorization` value keeps its scheme word, such as `Bearer`, so the log still shows
        // which scheme a request used. The scheme is not secret.
        Some(scheme) if !ambiguous && decoded == "authorization" => (scheme.end(), scheme.end()),
        Some(scheme) if !ambiguous => (scheme.end(), scheme.start()),
        _ => (separator.end(), separator.end()),
    };
    let mut end = value_end(text, value_start);
    if end == value_start {
        return Err(name.end());
    }
    if decoded == "authorization" && found.name("scheme").is_none() {
        end = second_word_end(text, end);
    }
    let kept = &text[name.start()..kept_end];
    Ok((end, format!("{lead}{kept}{REDACTED}")))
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
