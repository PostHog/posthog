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

const EXPLICIT_NAMES: &str = "token api_key personal_api_key access_token refresh_token id_token \
    client_secret secret password passwd signature x-amz-signature x-amz-credential \
    x-amz-security-token x-goog-signature x-goog-credential apikey api-key authorization \
    auth_token code_verifier client_assertion subject_token actor_token id_token_hint";

const AMBIGUOUS_NAMES: &str = "code key sig auth appid";

const QUOTE: &str = r#"\s*(?:\\?["']\s*)?"#;
const VALUE: &str = r#"[^\s&#"'<>\\,;]+"#;
const PARAMETER_START: &str = "%3[Ff]|%26|%23";
const NAME_ESCAPE: &str = "%(?:3[0-9]|[46][1-9A-Fa-f]|[57][0-9Aa]|5[Ff]|2[DdEe])";

static ESCAPE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("%[0-9A-Fa-f]{2}").expect("the escape pattern is valid"));

static CREDENTIAL_NAME_SUFFIX: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"[_.-](?:secret|token|password|passwd|signature|credential|api[_-]?key)$")
        .expect("the credential name suffix pattern is valid")
});

static USER_INFO: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b([A-Za-z][A-Za-z0-9+.-]{0,31}://)[^\s/?#]*@")
        .expect("the user info pattern is valid")
});

static ASSIGNMENT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r"(?P<lead>{PARAMETER_START}|^|[^A-Za-z0-9_%])(?P<name>(?:[A-Za-z0-9_.-]|{NAME_ESCAPE}){{1,48}})(?P<separator>{QUOTE}(?:[=:]|%3[Dd]){QUOTE}(?:(?i:bearer|basic|token|digest)\s+)?){VALUE}"
    ))
    .expect("the assignment pattern is valid")
});

static BEARER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b(?P<scheme>(?i:bearer)(?:\s+|%20|\+))(?P<token>(?:[A-Za-z0-9._~+/=-]|%[0-9A-Fa-f]{2})+)")
        .expect("the bearer pattern is valid")
});

static KEY_PREFIX: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?P<lead>%[0-9A-Fa-f]{2}|^|[^A-Za-z0-9_])(?:ph[sxarhe]_[A-Za-z0-9]+|gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|sk-ant-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{16,}|xox[bpa]-[A-Za-z0-9-]+)")
        .expect("the key prefix pattern is valid")
});

pub fn scrub_log_text(text: &str) -> String {
    let text = USER_INFO.replace_all(text, "$1");
    let text = rewrite(&text, &ASSIGNMENT, assignment);
    let text = rewrite(&text, &BEARER, bearer);
    KEY_PREFIX
        .replace_all(&text, format!("${{lead}}{REDACTED}"))
        .into_owned()
}

pub fn scrub_value(key: &str, value: Value) -> Value {
    walk(key, value, 0)
}

pub fn is_credential_name(name: &str) -> bool {
    let name = percent_decode(name).to_ascii_lowercase();
    is_listed(EXPLICIT_NAMES, &name) || CREDENTIAL_NAME_SUFFIX.is_match(&name)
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
    decide: impl Fn(&Captures) -> Result<String, usize>,
) -> Cow<'a, str> {
    let mut output = String::new();
    let mut kept = 0;
    let mut from = 0;
    let mut changed = false;
    while let Some(found) = pattern.captures_at(text, from) {
        let whole = found.get(0).expect("a match has a whole group");
        match decide(&found) {
            Ok(replacement) => {
                output.push_str(&text[kept..whole.start()]);
                output.push_str(&replacement);
                kept = whole.end();
                from = whole.end();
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

fn assignment(found: &Captures) -> Result<String, usize> {
    let name = found.name("name").expect("the name group is set");
    let lead = &found["lead"];
    let separator = &found["separator"];
    let decoded = percent_decode(name.as_str()).to_ascii_lowercase();
    let ambiguous = is_listed(AMBIGUOUS_NAMES, &decoded)
        && (matches!(lead, "?" | "&" | "#" | ";") || lead.starts_with('%'))
        && (separator == "=" || separator.eq_ignore_ascii_case("%3d"));
    if !ambiguous && !is_credential_name(name.as_str()) {
        return Err(name.end());
    }
    Ok(format!("{lead}{}{separator}{REDACTED}", name.as_str()))
}

fn bearer(found: &Captures) -> Result<String, usize> {
    let token = found.name("token").expect("the token group is set");
    if !looks_like_token(token.as_str()) {
        return Err(token.start());
    }
    Ok(format!("{}{REDACTED}", &found["scheme"]))
}

fn looks_like_token(token: &str) -> bool {
    let decoded = percent_decode(token);
    let has_digit = decoded.bytes().any(|byte| byte.is_ascii_digit());
    let mixed_case = decoded.bytes().any(|byte| byte.is_ascii_lowercase())
        && decoded.bytes().any(|byte| byte.is_ascii_uppercase());
    token.len() >= 16 && (has_digit || mixed_case)
}

fn is_listed(names: &str, name: &str) -> bool {
    names.split_whitespace().any(|listed| listed == name)
}

fn percent_decode(text: &str) -> Cow<'_, str> {
    ESCAPE.replace_all(text, |escape: &Captures| {
        let byte = u8::from_str_radix(&escape[0][1..], 16).expect("an escape holds two hex digits");
        char::from(byte).to_string()
    })
}
