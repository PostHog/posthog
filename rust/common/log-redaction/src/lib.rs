mod writer;

use std::borrow::Cow;
use std::sync::LazyLock;

use regex::{Captures, Regex};
use url::Url;

pub use writer::{ScrubbingMakeWriter, ScrubbingWriter};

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
    "authorization",
    "code_verifier",
    "client_assertion",
    "subject_token",
    "actor_token",
    "id_token_hint",
];

const SPECIAL_SCHEMES: &[&str] = &["http", "https", "ws", "wss", "ftp"];

const UNDERSCORE: &str = "(?:_|%5[Ff])";
const HYPHEN: &str = "(?:-|%2[Dd])";
const ESCAPE: &str = r"%[0-9A-Fa-f]{2}|\\[bfnrt]|\\u[0-9A-Fa-f]{4}|\x1b\[[0-9;]*m";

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
        format!(
            "{}{}{UNDERSCORE}{}+",
            literal("ph"),
            one_of("sxarhe"),
            body("A-Za-z0-9")
        ),
        format!(
            "{}{UNDERSCORE}{}+{UNDERSCORE}{}+",
            literal("ghs"),
            body("A-Za-z0-9"),
            body("A-Za-z0-9_.-")
        ),
        format!(
            "{}{}{UNDERSCORE}{}+",
            literal("gh"),
            one_of("pousr"),
            body("A-Za-z0-9")
        ),
        format!(
            "{}{UNDERSCORE}{}{UNDERSCORE}{}+",
            literal("github"),
            literal("pat"),
            body("A-Za-z0-9_")
        ),
        format!(
            "{}{HYPHEN}{}{HYPHEN}{}+",
            literal("sk"),
            literal("ant"),
            body("A-Za-z0-9_-")
        ),
        format!("{}{HYPHEN}{}{{16,}}", literal("sk"), body("A-Za-z0-9_-")),
        format!(
            "{}{}{HYPHEN}{}+",
            literal("xox"),
            one_of("abeoprs"),
            body("A-Za-z0-9-")
        ),
        format!("{}{HYPHEN}{}+", literal("xapp"), body("A-Za-z0-9-")),
    ];
    Regex::new(&format!(
        r"(?:(?-u:\b)|(?P<encoded>{ESCAPE})|(?P<before>[^A-Za-z0-9_]))(?:{})",
        shapes.join("|")
    ))
    .expect("the secret shape patterns are valid")
});

const NOT_ENCODED_SPACE: &str = "%(?:0[0-8BCEFbcef]|2[1-9A-Fa-f]|[13-9A-Fa-f][0-9A-Fa-f])";

const KEY_ESCAPE: &str = "%(?:3[0-9]|[46][1-9A-Fa-f]|[57][0-9Aa]|5[Ff]|2[Dd])";

static BEARER: LazyLock<Regex> = LazyLock::new(|| bearer_pattern("A-Za-z0-9._~+/=-"));

fn bearer_pattern(token_chars: &str) -> Regex {
    Regex::new(&format!(
        r"(?:(?-u:\b)|(?P<encoded>{ESCAPE}))(?i:bearer)(?:\s|%20|\+|\\[nrt])+(?P<token>(?:[{token_chars}]|{NOT_ENCODED_SPACE})+)"
    ))
    .expect("the bearer pattern is valid")
}

const URL_SCHEME: &str = r"(?:[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}|(?i:https?|wss?|ftp):/)";

static URL_PREFIX: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r"(?:(?-u:\b)|(?P<colour>\x1b\[[0-9;]*m)){URL_SCHEME}"
    ))
    .expect("the url start pattern is valid")
});

static COMMA_BEFORE_URL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r",[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}")
        .expect("the comma before url pattern is valid")
});

static REDIRECT_START: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}|[/\\])")
        .expect("the redirect start pattern is valid")
});

static COMMA_FIELD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r",[A-Za-z_][A-Za-z0-9_.-]*=").expect("the comma field pattern is valid")
});

static FIELD_AHEAD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^,([A-Za-z_][A-Za-z0-9_.-]*)=").expect("the field ahead pattern is valid")
});

static URL_AHEAD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^,[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}").expect("the url ahead pattern is valid")
});

static TOKEN_VALUE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:[A-Za-z0-9._~+/=:@*$?!-]|%[0-9A-Fa-f]{2})*")
        .expect("the token value pattern is valid")
});

static HOST_BEFORE_QUOTE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(?:[a-z0-9-]*\.[a-z0-9.-]*|localhost)(?::[0-9]+)?$")
        .expect("the host before quote pattern is valid")
});

static SCHEME_AND_SLASHES: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}")
        .expect("the scheme and slashes pattern is valid")
});

static AUTHORIZATION_BEARER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r#"(?P<prefix>(?:(?-u:\b)|{ESCAPE})(?i:authorization)["']?\s*[:=]\s*(?:["']\s*)?)(?i:bearer)(?:\s+|%20|\+)(?:[A-Za-z0-9._~+/=-]|%[0-9A-Fa-f]{{2}})+"#
    ))
    .expect("the authorization bearer pattern is valid")
});

static HOST_AFTER_AT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(?:[^/\\?#&=]*[.:\[][^/\\?#&=]*|localhost)$")
        .expect("the host after at pattern is valid")
});

static NESTED_USER_INFO: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"((?-u:\b)[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})(?:[^/\\?#@':]*(?::[0-9]*(?:[^/\\?#@0-9'][^/\\?#@]*)?)?@)+")
        .expect("the nested user info pattern is valid")
});

fn escape_of(c: char) -> String {
    let hex: String = format!("{:02X}", u32::from(c))
        .chars()
        .map(|digit| match digit {
            'A'..='F' => format!("[{digit}{}]", digit.to_ascii_lowercase()),
            _ => digit.to_string(),
        })
        .collect();
    format!("%{hex}")
}

fn literal(chars: &str) -> String {
    chars
        .chars()
        .map(|c| format!("(?:{c}|{})", escape_of(c)))
        .collect()
}

fn one_of(chars: &str) -> String {
    let escapes: Vec<String> = chars.chars().map(escape_of).collect();
    format!("(?:[{chars}]|{})", escapes.join("|"))
}

fn body(chars: &str) -> String {
    format!("(?:[{chars}]|{KEY_ESCAPE})")
}

pub fn scrub_url_for_logs(input: &str) -> String {
    scrub_url(input, Place::Alone)
}

pub fn scrub_log_text(text: &str) -> Cow<'_, str> {
    replace_if_changed(scrub_urls_in_text(text), redact_secret_shapes)
}

fn starts_on_escape_letter(text: &str, start: usize) -> bool {
    let backslashes = text[..start]
        .bytes()
        .rev()
        .take_while(|&byte| byte == b'\\')
        .count();
    backslashes % 2 == 1
}

fn scrub_urls_in_text(text: &str) -> Cow<'_, str> {
    let mut scrubbed = String::new();
    let mut changed = false;
    let mut kept_until = 0;
    loop {
        let url = next_url(text, kept_until);
        let between_end = url.map_or(text.len(), |(start, _)| start);
        changed |= redact_bearer_between_urls(&mut scrubbed, text, kept_until, between_end);
        let Some((start, end)) = url else {
            break;
        };
        let scrubbed_url = scrub_url(&text[start..end], Place::InText);
        changed |= scrubbed_url != text[start..end];
        scrubbed.push_str(&scrubbed_url);
        kept_until = end;
    }
    if changed {
        Cow::Owned(scrubbed)
    } else {
        Cow::Borrowed(text)
    }
}

fn redact_bearer_between_urls(scrubbed: &mut String, text: &str, from: usize, to: usize) -> bool {
    let mut kept = from;
    let mut changed = false;
    while let Some(found) = AUTHORIZATION_BEARER.captures_at(&text[..to], kept) {
        let bearer_start = found.name("prefix").expect("the prefix group is set").end();
        redact_prose_bearer(scrubbed, text, kept, bearer_start);
        scrubbed.push_str(REDACTED);
        kept = found.get(0).expect("a match has a whole group").end();
        changed = true;
    }
    redact_prose_bearer(scrubbed, text, kept, to) || changed
}

fn redact_prose_bearer(scrubbed: &mut String, text: &str, from: usize, to: usize) -> bool {
    let mut kept = from;
    let mut search_from = from;
    while let Some(found) = BEARER.captures_at(&text[..to], search_from) {
        let whole = found.get(0).expect("a match has a whole group");
        search_from = whole.end();
        if looks_like_token(&found["token"]) && !starts_on_escape_letter(text, whole.start()) {
            scrubbed.push_str(&text[kept..whole.start()]);
            scrubbed.push_str(&redaction(&found));
            kept = whole.end();
        }
    }
    scrubbed.push_str(&text[kept..to]);
    kept != from
}

fn next_url(text: &str, mut from: usize) -> Option<(usize, usize)> {
    loop {
        let prefix = URL_PREFIX.captures_at(text, from)?;
        let start = url_start(&prefix);
        let scheme_end = prefix.get(0)?.end();
        from = scheme_end;
        if slashes_end_on_escape(text, scheme_end) {
            continue;
        }
        return Some((
            start,
            end_of_url(text, start, url_rest_end(text, scheme_end)),
        ));
    }
}

fn url_rest_end(text: &str, from: usize) -> usize {
    text[from..]
        .char_indices()
        .map(|(offset, c)| (from + offset, c))
        .find(|&(at, c)| {
            c.is_whitespace()
                || matches!(c, '"' | '<' | '>' | '`')
                || (c == ','
                    && (FIELD_AHEAD.is_match(&text[at..]) || URL_AHEAD.is_match(&text[at..])))
        })
        .map_or(text.len(), |(at, _)| at)
}

fn end_of_url(text: &str, start: usize, mut end: usize) -> usize {
    loop {
        let resume = match FIELD_AHEAD.captures(&text[end..]) {
            Some(field) if is_credential_name(&field[1]) => Some(end + field[0].len()),
            _ => credential_name_across_break(text, start, end)
                .max(user_info_across_quote(text, start, end)),
        };
        match resume {
            Some(resume) => end = url_rest_end(text, resume),
            None => return end,
        }
    }
}

fn credential_name_across_break(text: &str, start: usize, end: usize) -> Option<usize> {
    if !text[end..].starts_with(['\t', '\n', '\r']) {
        return None;
    }
    let mark = text[start..end].rfind(['?', '&', '='])? + start;
    if text[mark..].starts_with('=') {
        return None;
    }
    let equals = text[end..]
        .char_indices()
        .find(|&(_, c)| !matches!(c, '\t' | '\n' | '\r') && is_name_stop(c))
        .map_or(text.len(), |(offset, _)| end + offset);
    (text[equals..].starts_with('=') && is_credential_name(name_in_text(&text[mark + 1..equals])))
        .then_some(equals)
}

fn is_name_stop(c: char) -> bool {
    c.is_whitespace() || matches!(c, '"' | '<' | '>' | '`' | ',' | '=' | '&' | '?' | '#')
}

fn is_authority_end(c: char) -> bool {
    matches!(c, '/' | '\\' | '?' | '#' | '@')
}

fn user_info_across_quote(text: &str, start: usize, end: usize) -> Option<usize> {
    if !text[end..].starts_with('"') {
        return None;
    }
    let slashes_end = start + SCHEME_AND_SLASHES.find(&text[start..end])?.end();
    if text[slashes_end..end].contains(is_authority_end) {
        return None;
    }
    let after_quote = end + 1;
    let at = text[after_quote..]
        .char_indices()
        .find(|&(_, c)| c.is_whitespace() || matches!(c, '"' | ',') || is_authority_end(c))
        .map_or(text.len(), |(offset, _)| after_quote + offset);
    text[at..].starts_with('@').then_some(at)
}

fn slashes_end_on_escape(text: &str, scheme_end: usize) -> bool {
    let slashes_end = scheme_end
        + text[scheme_end..]
            .bytes()
            .take_while(|byte| matches!(byte, b'/' | b'\\'))
            .count();
    starts_on_escape_letter(text, slashes_end)
}

fn url_start(captures: &Captures) -> usize {
    let found = captures.get(0).expect("a match has a whole group");
    captures
        .name("colour")
        .map_or(found.start(), |colour| colour.end())
}

fn looks_like_token(token: &str) -> bool {
    token.len() >= 16 && (has_digit(token) || has_mixed_case(token))
}

fn has_mixed_case(token: &str) -> bool {
    let decoded = decode_escapes(token);
    decoded.iter().any(u8::is_ascii_lowercase) && decoded.iter().skip(1).any(u8::is_ascii_uppercase)
}

fn has_digit(token: &str) -> bool {
    decode_escapes(token).iter().any(u8::is_ascii_digit)
}

fn decode_escapes(token: &str) -> Vec<u8> {
    let bytes = token.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut at = 0;
    while at < bytes.len() {
        let escaped = (bytes[at] == b'%')
            .then(|| token.get(at + 1..at + 3))
            .flatten()
            .and_then(|hex| u8::from_str_radix(hex, 16).ok());
        match escaped {
            Some(byte) => {
                decoded.push(byte);
                at += 3;
            }
            None => {
                decoded.push(bytes[at]);
                at += 1;
            }
        }
    }
    decoded
}

fn looks_like_token_in_url(token: &str) -> bool {
    token.split('+').any(looks_like_token_part)
}

fn looks_like_token_part(part: &str) -> bool {
    let decoded = decode_escapes(part);
    part.len() >= 16
        || decoded.iter().any(|byte| b".~+/=".contains(byte))
        || (decoded.iter().any(u8::is_ascii_digit) && decoded.iter().any(u8::is_ascii_alphabetic))
}

#[derive(Clone, Copy, PartialEq)]
enum Place {
    Alone,
    InText,
}

fn scrub_url(input: &str, place: Place) -> String {
    let keep_fragment = place == Place::InText;
    let text = clear_parsed_user_info(strip_user_info(input, place), place);
    let (before_fragment, fragment) = match text.split_once('#') {
        Some((before, fragment)) => (before, Some(fragment)),
        None => (text.as_ref(), None),
    };
    let (head, query) = match before_fragment.split_once('?') {
        Some((head, query)) => (head, Some(query)),
        None => (before_fragment, None),
    };
    let mut params = String::new();
    if let Some(query) = query {
        params.push('?');
        params.push_str(&redact_credential_params(query, place));
    }
    if let (true, Some(fragment)) = (keep_fragment, fragment) {
        params.push('#');
        params.push_str(&redact_credential_params(fragment, place));
    }
    let scrubbed = format!(
        "{}{}",
        redact_bearer_in_url(&BEARER, &strip_nested_user_info(head), place),
        redact_bearer_in_url(&BEARER, &params, place)
    );
    redact_secret_shapes(&scrubbed).into_owned()
}

fn redact_bearer_in_url<'a>(bearer: &Regex, text: &'a str, place: Place) -> Cow<'a, str> {
    bearer.replace_all(text, |found: &Captures| {
        let start = found.get(0).expect("a match has a whole group").start();
        let escape_letter = place == Place::InText && starts_on_escape_letter(text, start);
        let token = place == Place::Alone || looks_like_token_in_url(&found["token"]);
        if token && !escape_letter {
            redaction(found)
        } else {
            found[0].to_owned()
        }
    })
}

fn redact_secret_shapes(text: &str) -> Cow<'_, str> {
    SECRET_SHAPE.replace_all(text, redaction)
}

fn redaction(found: &Captures) -> String {
    let kept = |group: &str| found.name(group).map_or("", |prefix| prefix.as_str());
    format!("{}{}{REDACTED}", kept("before"), kept("encoded"))
}

fn replace_if_changed<'a>(
    text: Cow<'a, str>,
    replace: impl Fn(&str) -> Cow<'_, str>,
) -> Cow<'a, str> {
    let changed = match replace(&text) {
        Cow::Owned(changed) => Some(changed),
        Cow::Borrowed(_) => None,
    };
    changed.map_or(text, Cow::Owned)
}

fn strip_user_info(text: &str, place: Place) -> Cow<'_, str> {
    let Some((start, special)) = authority_start(text) else {
        return Cow::Borrowed(text);
    };
    let end = delimiter_after(text, start, special);
    let mut at = text[start..end].rfind('@').map(|offset| start + offset);
    let host_start = at.map_or(start, |at| at + 1);
    if has_invalid_port(&text[host_start..end]) {
        let joined = COMMA_BEFORE_URL
            .find_at(text, start)
            .map(|joined| joined.start());
        let from_path = text[end..].starts_with(['/', '\\']);
        let query = text[end..]
            .find(|c| {
                if from_path {
                    matches!(c, '?' | '#')
                } else {
                    matches!(c, '=' | '&')
                }
            })
            .map(|offset| end + offset);
        let before =
            |limit: Option<usize>, following: usize| limit.is_none_or(|limit| following < limit);
        if let Some(following) = text[end..]
            .find('@')
            .map(|offset| end + offset)
            .filter(|&following| before(joined, following) && before(query, following))
        {
            let limit = delimiter_after(text, following, special);
            at = text[start..limit]
                .rfind('@')
                .map(|offset| start + offset)
                .filter(|&at| {
                    HOST_AFTER_AT.is_match(&text[at + 1..delimiter_after(text, at + 1, special)])
                });
        }
    }
    match at {
        Some(at) if place == Place::InText && keeps_quoted_user(&text[start..at]) => {
            Cow::Borrowed(text)
        }
        Some(at) => Cow::Owned(format!("{}{}", &text[..start], &text[at + 1..])),
        None => Cow::Borrowed(text),
    }
}

fn keeps_quoted_user(user_info: &str) -> bool {
    user_info.split_once('\'').is_some_and(|(before_quote, _)| {
        !user_info.contains(':') || HOST_BEFORE_QUOTE.is_match(before_quote)
    })
}

fn clear_parsed_user_info(text: Cow<'_, str>, place: Place) -> Cow<'_, str> {
    let Ok(mut url) = Url::parse(&text) else {
        return text;
    };
    let user_info = match url.password() {
        Some(password) => format!("{}:{password}", url.username()),
        None => url.username().to_owned(),
    };
    let quoted_user = place == Place::InText
        && (keeps_quoted_user(&user_info)
            || (url.password().is_none() && url.username().contains("%27")));
    if (url.username().is_empty() && url.password().is_none()) || quoted_user {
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

fn strip_nested_user_info(text: &str) -> Cow<'_, str> {
    NESTED_USER_INFO.replace_all(text, |found: &Captures| {
        let whole = &found[0];
        let scheme = &found[1];
        let user_info_end = COMMA_FIELD
            .find(&whole[scheme.len()..])
            .map_or(whole.len(), |comma| scheme.len() + comma.start());
        match whole[..user_info_end].rfind('@') {
            Some(at) if at >= scheme.len() => format!("{scheme}{}", &whole[at + 1..]),
            _ => whole.to_owned(),
        }
    })
}

fn redact_credential_params(params: &str, place: Place) -> String {
    let params = params
        .split('&')
        .map(strip_nested_user_info)
        .collect::<Vec<_>>()
        .join("&");
    let mut kept = String::with_capacity(params.len());
    let mut start = 0;
    while start < params.len() {
        let Some(name_end) = params[start..]
            .find(['=', '&', '?'])
            .map(|offset| start + offset)
        else {
            break;
        };
        let name = &params[start..name_end];
        let value_start = name_end + 1;
        let has_value = params[name_end..].starts_with('=');
        let judged_name = match place {
            Place::InText => name_in_text(name),
            Place::Alone => name,
        };
        if has_value && is_credential_name(judged_name) {
            kept.push_str(name);
            kept.push('=');
            match place {
                Place::InText => {
                    let value_end = value_start
                        + TOKEN_VALUE
                            .find(&params[value_start..])
                            .map_or(0, |token| token.end());
                    if value_end > value_start {
                        kept.push_str(REDACTED);
                    }
                    start = value_end;
                }
                Place::Alone => {
                    kept.push_str(REDACTED);
                    let Some(value_end) = params[value_start..].find('&') else {
                        return kept;
                    };
                    kept.push('&');
                    start = value_start + value_end + 1;
                }
            }
            continue;
        }
        let end = if has_value {
            safe_value_end(&params, value_start)
        } else {
            Some(name_end)
        };
        let Some(end) = end else {
            break;
        };
        kept.push_str(&params[start..=end]);
        start = end + 1;
    }
    kept.push_str(&params[start..]);
    kept
}

fn name_in_text(name: &str) -> &str {
    let start = name
        .char_indices()
        .rev()
        .find(|&(_, c)| is_name_break(c))
        .map_or(0, |(at, c)| at + c.len_utf8());
    &name[start..]
}

fn is_name_break(c: char) -> bool {
    (c.is_whitespace() && !matches!(c, '\t' | '\n' | '\r'))
        || matches!(
            c,
            '(' | ')'
                | '\''
                | '"'
                | '`'
                | ','
                | ';'
                | '['
                | ']'
                | '{'
                | '}'
                | '<'
                | '>'
                | '|'
                | '\\'
        )
}

fn safe_value_end(params: &str, value_start: usize) -> Option<usize> {
    let value = &params[value_start..];
    let nested_query = REDIRECT_START.is_match(value);
    value
        .find(|c| c == '&' || (nested_query && matches!(c, '?' | '#')))
        .map(|offset| value_start + offset)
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
    use super::{scrub_log_text, scrub_url_for_logs};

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
            ("bearer", "https://example.com/?h=Bearer%20fake.jwt-token-1".into(), "https://example.com/?h=[REDACTED]".into()),
            ("bearer_with_space", "Bearer fake.jwt-token-1 sent".into(), "[REDACTED] sent".into()),
            ("bearer_lowercase", "https://example.com/?h=bearer%20fake.jwt-token-1".into(), "https://example.com/?h=[REDACTED]".into()),
            ("bearer_encoded_token", "https://example.com/?h=Bearer%20fake%2Ejwt%2Dtoken&x=1".into(), "https://example.com/?h=[REDACTED]&x=1".into()),
            ("encoded_token_body", "https://example.com/?a=phx_fake%31secret&b=1".into(), "https://example.com/?a=[REDACTED]&b=1".into()),
            ("bearer_with_slash", "Bearer fake/token+x=1 sent".into(), "[REDACTED] sent".into()),
            ("short_bearer_value", "https://example.com/?h=Bearer%20fixture".into(), "https://example.com/?h=[REDACTED]".into()),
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
            ("invalid_port_then_at_in_a_query_flag", "https://example.com:bad?contact@host&token=fake".into(), "https://example.com:bad?contact@host&token=[REDACTED]".into()),
            ("rust_extra_fallback_question_mark_in_credential_value", "https://example.com:bad?token=a?b@c".into(), "https://example.com:bad?token=[REDACTED]".into()),
            ("rust_extra_redirect_url_in_query_value", "https://example.com/auth?next=https://u:pw@example.org/cb?token=fake&page=2".into(), "https://example.com/auth?next=https://example.org/cb?token=[REDACTED]&page=2".into()),
            ("rust_extra_at_colon_and_slash_in_password", "postgres://alice:pa@ss:word/rest@db.example.com/app".into(), "postgres://db.example.com/app".into()),
            ("rust_extra_authorization_param", "https://example.com/?Authorization=opaque&page=2".into(), "https://example.com/?Authorization=[REDACTED]&page=2".into()),
            ("rust_extra_more_slack_prefixes", "https://example.com/xoxs-fake-1/x?v=xoxe-fake-2".into(), "https://example.com/[REDACTED]/x?v=[REDACTED]".into()),
            ("rust_extra_nested_url_then_password_with_at", "https://example.com/cb?next=https://example.org&password=pa@ss".into(), "https://example.com/cb?next=https://example.org&password=[REDACTED]".into()),
            ("rust_extra_nested_url_in_path", "https://proxy.example.com/https://u:pw@example.org/a".into(), "https://proxy.example.com/https://example.org/a".into()),
            ("rust_extra_equals_in_redirect_path", "https://example.com/cb?next=https://example.org/a=b?token=fake&page=2".into(), "https://example.com/cb?next=https://example.org/a=b?token=[REDACTED]&page=2".into()),
            ("rust_extra_credential_word_in_plain_value_kept", "https://example.com/?q=token=abc".into(), "https://example.com/?q=token=abc".into()),
            ("rust_extra_nested_user_info_with_two_at_signs", "https://example.com/cb?next=https://alice@mail:dummy@example.org/cb".into(), "https://example.com/cb?next=https://example.org/cb".into()),
            ("rust_extra_empty", "".into(), "".into()),
            (
                "rust_extra_fallback_at_in_credential_query_value",
                "https://example.com:bad?token=part1@part2".into(),
                "https://example.com:bad?token=[REDACTED]".into(),
            ),
            (
                "rust_extra_fallback_at_in_credential_fragment_value",
                "https://example.com:bad#access_token=part1@part2".into(),
                "https://example.com:bad".into(),
            ),
            (
                "rust_extra_bearer_with_mixed_separators",
                "Bearer+ fake-token-1 sent".into(),
                "[REDACTED] sent".into(),
            ),
        ];

        for (name, input, expected) in cases {
            assert_eq!(scrub_url_for_logs(&input), expected, "case: {name}");
        }
    }

    #[test]
    fn scrubs_urls_and_secrets_in_log_text() {
        let cases = [
            ("url_in_sentence", "Fetching 'https://user:pw@example.com/a?api_key=abc&page=2#x' failed", "Fetching 'https://example.com/a?api_key=[REDACTED]&page=2#x' failed"),
            ("two_urls", "from http://example.com/?token=a to wss://u:p@example.com/s", "from http://example.com/?token=[REDACTED] to wss://example.com/s"),
            ("secret_shape_outside_url", "key phx_fakeSecret123 rejected", "key [REDACTED] rejected"),
            ("posthog_key_after_bearer", "Authorization: Bearer phx_fakeSecret123", "Authorization: [REDACTED]"),
            ("bearer_token_in_text", "Authorization: Bearer fake0token0value0x sent", "Authorization: [REDACTED] sent"),
            ("credentials_in_fragment", "redirect to https://example.com/cb#access_token=fake&state=s&next=https://u:pw@example.com/x done", "redirect to https://example.com/cb#access_token=[REDACTED]&state=s&next=https://example.com/x done"),
            ("backslash_user_info", "GET https:\\\\user:pw@example.com/a failed", "GET https:\\\\example.com/a failed"),
            ("tab_in_scheme_user_info", "GET ht\ttps://user:pw@example.com/a failed", "GET ht\ttps://example.com/a failed"),
            ("url_after_non_ascii_letter", "日本https://user:pw@example.com/a", "日本https://example.com/a"),
            ("url_before_control_character", "url=https://example.com/?token=fake\u{1b}[0m done", "url=https://example.com/?token=[REDACTED]\u{1b}[0m done"),
            ("posthog_key_inside_bearer", "sent Bearer abc.phx_fakeSecret123.rest0123 ok", "sent [REDACTED] ok"),
            ("punctuation_ends_a_credential_value_in_text", "login https://example.com/?password=hunter2)tail&a=pre'fix,part done", "login https://example.com/?password=[REDACTED])tail&a=pre'fix,part done"),
            ("bracketed_url_then_sentence_end", "See (https://example.com/?token=fixture).", "See (https://example.com/?token=[REDACTED])."),
            ("safe_value_then_comma_fields", "url=https://example.com/docs?event=signup,status=failed&code=503", "url=https://example.com/docs?event=signup,status=failed&code=503"),
            ("invalid_port_then_at_in_a_file_name_kept", "GET https://example.com:bad/report@v2 failed", "GET https://example.com:bad/report@v2 failed"),
            ("credentials_joined_by_a_comma", "GET https://example.com/?token=fake,api_key=fake done", "GET https://example.com/?token=[REDACTED],api_key=[REDACTED] done"),
            ("hash_router_query", "open https://example.com/#/reset?token=fake&step=2 now", "open https://example.com/#/reset?token=[REDACTED]&step=2 now"),
            ("bearer_in_url_without_digit", "GET https://example.com/?h=Bearer%20onlyletterstoken done", "GET https://example.com/?h=[REDACTED] done"),
            ("file_url_in_fragment", "See https://example.com/ci#file:///build@cache/report.log for details", "See https://example.com/ci#file:///build@cache/report.log for details"),
            ("url_in_json_string", r#"{"message":"fetch \"https://example.com/?token=fake\" failed"}"#, r#"{"message":"fetch \"https://example.com/?token=[REDACTED]\" failed"}"#),
            ("special_scheme_with_one_slash", "see https:/user:pw@example.com/a", "see https:/example.com/a"),
            ("redirect_url_in_query_value", "login https://example.com/auth?next=https://u:pw@example.org/cb?token=fake&page=2 done", "login https://example.com/auth?next=https://example.org/cb?token=[REDACTED]&page=2 done"),
            ("question_mark_in_fragment_credential", "open https://example.com/cb#access_token=fa?ke&state=s now", "open https://example.com/cb#access_token=[REDACTED]&state=s now"),
            ("question_mark_in_hash_router_credential", "open https://example.com/#/reset?token=fake?tail&step=2 now", "open https://example.com/#/reset?token=[REDACTED]&step=2 now"),
            ("apostrophe_in_password", "GET https://user:pa'ss@example.com/a failed", "GET https://example.com/a failed"),
            ("quoted_url_then_user_info_kept", "see 'https://example.com'user:pw@example.org", "see 'https://example.com'user:pw@example.org"),
            ("apostrophes_in_host", "see https://host'by'someone@example.com", "see https://host'by'someone@example.com"),
            ("comma_separated_urls", "urls=https://example.com/a,https://u:pw@example.org/b done", "urls=https://example.com/a,https://example.org/b done"),
            ("json_escape_before_key", r#"{"message":"line one\nphx_fakeSecret123"}"#, r#"{"message":"line one\n[REDACTED]"}"#),
            ("json_escape_before_bearer", r#"{"message":"auth\tBearer fake0token0value0x"}"#, r#"{"message":"auth\t[REDACTED]"}"#),
            ("json_escape_after_bearer", r#"{"message":"auth Bearer\tfake0token0value0x"}"#, r#"{"message":"auth [REDACTED]"}"#),
            ("ansi_colour_before_url", "url\x1b[2m=\x1b[0mhttps://user:pw@example.com/a?token=fake done", "url\x1b[2m=\x1b[0mhttps://example.com/a?token=[REDACTED] done"),
            ("ansi_colour_before_key", "key\x1b[2m=\x1b[0mphx_fakeSecret123 done", "key\x1b[2m=\x1b[0m[REDACTED] done"),
            ("ansi_colour_before_bearer", "auth\x1b[2m=\x1b[0mBearer fake0token0value0x done", "auth\x1b[2m=\x1b[0m[REDACTED] done"),
            ("json_unicode_escape_before_key", r#"{"message":"bell\u0007phx_fakeSecret123"}"#, r#"{"message":"bell\u0007[REDACTED]"}"#),
            ("fragment_in_nested_redirect", "open https://example.com/#/cb?next=https://example.org/cb#access_token=fake&step=2 now", "open https://example.com/#/cb?next=https://example.org/cb#access_token=[REDACTED]&step=2 now"),
            ("email_after_nested_url_kept", "GET https://example.com/?next=https://example.org&email=alice@example.com failed", "GET https://example.com/?next=https://example.org&email=alice@example.com failed"),
            ("query_of_a_comma_joined_url", "hosts https://a.example.com/?page=1,https://b.example.com/?token=fake done", "hosts https://a.example.com/?page=1,https://b.example.com/?token=[REDACTED] done"),
            ("at_sign_in_nested_password", "GET https://example.com/cb?next=https://user:first@second@example.org/a&page=2 failed", "GET https://example.com/cb?next=https://example.org/a&page=2 failed"),
            ("quoted_urls_then_email_kept", "'https://a.example.com/x'ws://b.example.com'someone@example.com' done", "'https://a.example.com/x'ws://b.example.com'someone@example.com' done"),
            ("apostrophe_in_path", "GET https://example.com/O'Brien?token=fake&page=2 failed", "GET https://example.com/O'Brien?token=[REDACTED]&page=2 failed"),
            ("quoted_url_then_fields_kept", "Event: 'https://example.com/p?event=signup',status=500 done", "Event: 'https://example.com/p?event=signup',status=500 done"),
            ("apostrophe_in_nested_password", "GET https://a.example.com/?next=https://u:pa'ss@example.com/path failed", "GET https://a.example.com/?next=https://example.com/path failed"),
            ("apostrophe_path_in_json", r#"{"url":"https://example.com/O'Brien?token=fake","status":500}"#, r#"{"url":"https://example.com/O'Brien?token=[REDACTED]","status":500}"#),
            ("quoted_credential_url_then_fields", "url='https://example.com/?token=fake',status=failed", "url='https://example.com/?token=[REDACTED]',status=failed"),
            ("quoted_credential_urls_joined_by_comma", "'https://a.example.com/?token=fake','https://b.example.com/?password=fake' failed", "'https://a.example.com/?token=[REDACTED]','https://b.example.com/?password=[REDACTED]' failed"),
            ("apostrophe_and_comma_in_path", "GET https://example.com/a',b?token=fake failed", "GET https://example.com/a',b?token=[REDACTED] failed"),
            ("quoted_url_with_safe_last_param", "Event: 'https://example.com/p?token=fake&event=signup' done", "Event: 'https://example.com/p?token=[REDACTED]&event=signup' done"),
            ("invalid_port_before_a_comma_joined_url_kept", "hosts https://cdn.example.com:8443,https://assets.example.com/notice/@me done", "hosts https://cdn.example.com:8443,https://assets.example.com/notice/@me done"),
            ("invalid_port_then_at_in_fragment_kept", "GET https://example.com:bad/manual#contact=alice@example.com failed", "GET https://example.com:bad/manual#contact=alice@example.com failed"),
            ("invalid_port_then_at_in_a_query_value", "GET https://example.com:bad?token=prefix@secretSuffix failed", "GET https://example.com:bad?token=[REDACTED] failed"),
            ("fragment_credential_then_closing_paren", "Redirect (https://example.com/cb#access_token=fake),status=401", "Redirect (https://example.com/cb#access_token=[REDACTED]),status=401"),
            ("bearer_search_term_with_encoded_spaces_kept", "GET https://example.com/search?q=bearer%20bond%20prices done", "GET https://example.com/search?q=bearer%20bond%20prices done"),
            ("bearer_long_search_term_with_encoded_spaces_kept", "GET https://example.com/search?q=bearer%20bond%20prices%20this%20year done", "GET https://example.com/search?q=bearer%20bond%20prices%20this%20year done"),
            ("quoted_url_without_query_then_fields_kept", "from='https://example.com/help',reason='upstream?code=503'", "from='https://example.com/help',reason='upstream?code=503'"),
            ("quoted_credential_url_then_colon_field", "GET 'https://example.com/?token=fake':status=500", "GET 'https://example.com/?token=[REDACTED]':status=500"),
            ("bearer_search_term_of_short_words_kept", "GET https://example.com/search?q=bearer+bond+market+prices done", "GET https://example.com/search?q=bearer+bond+market+prices done"),
            ("short_jwt_like_bearer_in_url", "GET https://example.com/?h=Bearer%20fake.jwt-token done", "GET https://example.com/?h=[REDACTED] done"),
            ("key_then_encoded_space_keeps_next_word", "GET https://example.com/?q=phx_example%20public done", "GET https://example.com/?q=[REDACTED]%20public done"),
            ("json_newline_after_two_slash_scheme_kept", r#"{"msg":"see https:/\ncontact@example.com"}"#, r#"{"msg":"see https:/\ncontact@example.com"}"#),
            ("host_with_port_then_email_field_kept", "url=https://example.com:443,owner=someone@example.org done", "url=https://example.com:443,owner=someone@example.org done"),
            ("user_info_host_then_email_field_kept", "url=https://u:p@api.example.com,owner=someone@example.org done", "url=https://api.example.com,owner=someone@example.org done"),
            ("ipv6_host_then_email_field_kept", "url=https://[::1]:443,owner=someone@example.org done", "url=https://[::1]:443,owner=someone@example.org done"),
            ("host_only_url_then_email_field_kept", "url=https://docs.example.org,owner=someone@example.com done", "url=https://docs.example.org,owner=someone@example.com done"),
            ("bearer_with_an_encoded_digit", "auth failed: Bearer%20abcdefghijklmnop%31 sent", "auth failed: [REDACTED] sent"),
            ("bearer_with_encoded_punctuation_in_url", "GET https://example.com/?h=Bearer%20opaque%2Etoken done", "GET https://example.com/?h=[REDACTED] done"),
            ("bearer_search_term_with_encoded_comma_kept", "GET https://example.com/search?q=bearer+bond%2Cyield done", "GET https://example.com/search?q=bearer+bond%2Cyield done"),
            ("bearer_long_search_term_with_a_year_kept", "GET https://example.com/search?q=bearer+bond+market+prices+2026 done", "GET https://example.com/search?q=bearer+bond+market+prices+2026 done"),
            ("bearer_short_letters_token_in_url_kept", "GET https://example.com/?h=Bearer%20abcdefghijkl done", "GET https://example.com/?h=Bearer%20abcdefghijkl done"),
            ("bearer_search_term_with_a_year_kept", "GET https://example.com/search?q=bearer+bond+2026 done", "GET https://example.com/search?q=bearer+bond+2026 done"),
            ("key_then_encoded_slash_keeps_path", "GET https://example.com/keys/phx_fake%2Fdetails done", "GET https://example.com/keys/[REDACTED]%2Fdetails done"),
            ("nested_url_then_email_field_kept", "GET https://example.com/cb?next=https://example.org,owner=someone@example.net done", "GET https://example.com/cb?next=https://example.org,owner=someone@example.net done"),
            ("bracketed_url_then_fields_kept", "(https://example.com/?token=fake),status=failed&code=503", "(https://example.com/?token=[REDACTED]),status=failed&code=503"),
            ("bracketed_url_then_comma_joined_url", "(https://a.example.com/?token=fake),https://b.example.com/?token=fake done", "(https://a.example.com/?token=[REDACTED]),https://b.example.com/?token=[REDACTED] done"),
            ("bracketed_urls_in_a_row", "(https://a.example.com/?token=fake) (https://b.example.com/?token=fake) done", "(https://a.example.com/?token=[REDACTED]) (https://b.example.com/?token=[REDACTED]) done"),
            ("bracketed_url_with_apostrophe_then_fields_kept", "see (https://example.com/O'Brien?token=fake),status=failed", "see (https://example.com/O'Brien?token=[REDACTED]),status=failed"),
            ("bracketed_url_then_colon_field", "Fetch (https://example.com/?token=fake):status=503", "Fetch (https://example.com/?token=[REDACTED]):status=503"),
            ("bracketed_ipv6_url_keeps_port", "see [https://[::1]:8443/?token=fake] done", "see [https://[::1]:8443/?token=[REDACTED]] done"),
            ("question_mark_after_slash_in_search_kept", "GET https://example.com/docs?q=why/path?code=404 done", "GET https://example.com/docs?q=why/path?code=404 done"),
            ("credential_then_comma_fields", "GET https://example.com/?token=fixture,status=503,attempt=2", "GET https://example.com/?token=[REDACTED],status=503,attempt=2"),
            ("invalid_port_then_path_segments_before_at_kept", "GET https://example.com:bad/docs/@alice/profile failed", "GET https://example.com:bad/docs/@alice/profile failed"),
            ("question_mark_in_safe_value_kept", "GET https://example.com/search?q=what?code=404 done", "GET https://example.com/search?q=what?code=404 done"),
            ("bracketed_url_with_parens_in_path", "see (https://example.com/wiki/Foo_(bar)?token=fake) done", "see (https://example.com/wiki/Foo_(bar)?token=[REDACTED]) done"),
            ("quoted_safe_query_then_fields_kept", "url='https://example.com/?event=signup',result=ok&code=200 done", "url='https://example.com/?event=signup',result=ok&code=200 done"),
            ("json_newline_after_scheme_kept", r#"{"message":"see https:\ncontact@example.com"}"#, r#"{"message":"see https:\ncontact@example.com"}"#),
            ("bearer_search_term_in_text_kept", "GET https://example.com/search?q=bearer+bond done", "GET https://example.com/search?q=bearer+bond done"),
            ("json_string_inside_json", r#"{"log":"{\"url\":\"https://example.com/?token=fake\",\"status\":500}"}"#, r#"{"log":"{\"url\":\"https://example.com/?token=[REDACTED]\",\"status\":500}"}"#),
            ("json_backspace_escape_before_earer_kept", r#"{"msg":"key \bearer fakefaketoken1234 sent"}"#, r#"{"msg":"key \bearer fakefaketoken1234 sent"}"#),
            ("json_backspace_escape_before_earer_in_url_kept", r#"{"url":"https://example.com/?q=a\bearer%20fakefaketoken1234"}"#, r#"{"url":"https://example.com/?q=a\bearer%20fakefaketoken1234"}"#),
            ("json_escaped_backslash_before_bearer_in_url", r#"{"url":"https://example.com/?q=a\\bearer%20fakefaketoken1234"}"#, r#"{"url":"https://example.com/?q=a\\[REDACTED]"}"#),
            ("lowercase_bearer_token_in_a_header", "Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "Authorization: [REDACTED]"),
            ("short_bearer_token_in_a_json_header", r#"headers {"authorization": "Bearer abcdefgh"} sent"#, r#"headers {"authorization": "[REDACTED]"} sent"#),
            ("json_newline_after_scheme_slashes_kept", r#"{"msg":"see https://\nuser:pw@example.com/a"}"#, r#"{"msg":"see https://\nuser:pw@example.com/a"}"#),
            ("port_then_apostrophe_then_email_kept", "see http://a0a.example.com:0'someone@example.com done", "see http://a0a.example.com:0'someone@example.com done"),
            ("quoted_endpoint_then_email_kept", "endpoint='http://a.example.com:8080'alice@example.org", "endpoint='http://a.example.com:8080'alice@example.org"),
            ("digits_then_apostrophe_in_a_password", "GET https://alice:123'fixture@example.com/a done", "GET https://example.com/a done"),
            ("short_bearer_token_in_an_authorization_parameter", "GET https://example.com/?authorization=Bearer%20OnlyLetters&page=2 failed", "GET https://example.com/?authorization=[REDACTED]&page=2 failed"),
            ("json_escaped_backslash_before_closing_quote", r#"{"url":"https://example.com/?token=ab\\","status":500}"#, r#"{"url":"https://example.com/?token=[REDACTED]\\","status":500}"#),
            ("credential_before_a_comma_joined_url", "hosts https://a.example.com/?token=fake,https://u:pw@b.example.com/?event=signup done", "hosts https://a.example.com/?token=[REDACTED],https://b.example.com/?event=signup done"),
            ("non_ascii_letter_before_key", "認証phx_fakeSecret123 done", "認証[REDACTED] done"),
            ("non_ascii_letter_before_bearer", "認証Bearer fake0token0value0x done", "認証[REDACTED] done"),
            ("text_without_urls", "Function completed in 3ms.", "Function completed in 3ms."),
            ("completion_line", "Function completed in 12ms. Event: 'https://us.posthog.com/project/1/events/0190a1b2-c3d4/2026-12-01T12:00:00.000Z'", "Function completed in 12ms. Event: 'https://us.posthog.com/project/1/events/0190a1b2-c3d4/2026-12-01T12:00:00.000Z'"),
            ("flag_call_link", "Event: 'https://us.posthog.com/project/1/events/0190a1b2/2026-12-01T12:00:00Z?event=%24feature_flag_called'", "Event: 'https://us.posthog.com/project/1/events/0190a1b2/2026-12-01T12:00:00Z?event=%24feature_flag_called'"),
            ("json_body", r#"Fetch response:, {"status":200,"body":{"next":"https://api.example.com/v1/items?page=2&limit=50"}}"#, r#"Fetch response:, {"status":200,"body":{"next":"https://api.example.com/v1/items?page=2&limit=50"}}"#),
            ("stack_trace", "TypeError: Cannot read properties of undefined (reading 'url')\n    at fn (/app/src/utils.ts:12:5)", "TypeError: Cannot read properties of undefined (reading 'url')\n    at fn (/app/src/utils.ts:12:5)"),
            ("email_and_public_key", "Sending to someone@example.com with project token phc_fakePublicKey123", "Sending to someone@example.com with project token phc_fakePublicKey123"),
            ("credential_words_in_prose", "Missing token, key or secret. Check the password and the Bearer header.", "Missing token, key or secret. Check the password and the Bearer header."),
            ("bearer_without_token_shape", "Expected Bearer authentication-required, got Bearer <token>", "Expected Bearer authentication-required, got Bearer <token>"),
            ("secret_like_substrings", "task-0123456789abcdef0123 risk-assessment-weekly ghost_user phase_2 xoxo", "task-0123456789abcdef0123 risk-assessment-weekly ghost_user phase_2 xoxo"),
            ("urls_without_credentials", "postgres://localhost:5432/posthog and redis://example.com:6379/0 and http://[::1]:8000/x", "postgres://localhost:5432/posthog and redis://example.com:6379/0 and http://[::1]:8000/x"),
            ("url_then_punctuation", "Read the docs (see https://posthog.com/docs/cdp).", "Read the docs (see https://posthog.com/docs/cdp)."),
            ("fragment_then_fields", "Read (https://example.com/help#setup),status=failed", "Read (https://example.com/help#setup),status=failed"),
            ("non_url_schemes", "mailto:someone@example.com and file:///build@cache/report.log", "mailto:someone@example.com and file:///build@cache/report.log"),
            ("unicode_and_emoji", "🦔 café 日本語 https://example.com/日本?q=café", "🦔 café 日本語 https://example.com/日本?q=café"),
            ("json_field_with_an_email_after_a_url_kept", "{\"url\":\"https://example.com\",\"owner\":\"alice@example.org\"}", "{\"url\":\"https://example.com\",\"owner\":\"alice@example.org\"}"),
            ("url_then_comma_field_with_an_email_kept", "url=\"https://example.com\",owner=alice@example.org", "url=\"https://example.com\",owner=alice@example.org"),
            ("tab_inside_a_credential_name", "GET https://example.com/?to\tken=fixture-secret&x=1 done", "GET https://example.com/?to\tken=[REDACTED]&x=1 done"),
            ("quote_inside_a_password", "GET https://user:pa\"ss@example.com/path done", "GET https://example.com/path done"),
            ("apostrophe_in_a_user_name_with_a_password", "GET https://o'brien:fixture@example.com/x done", "GET https://example.com/x done"),
            ("exclamation_mark_in_a_password", "GET https://example.com/?password=!hunter2 done", "GET https://example.com/?password=[REDACTED] done"),
            ("plus_joined_name_ending_in_a_credential_word_kept", "GET https://example.com/?page+code=500&x=1 done", "GET https://example.com/?page+code=500&x=1 done"),
            ("colon_in_a_parameter_name_kept", "GET https://example.com/?filter:code=200&x=1 done", "GET https://example.com/?filter:code=200&x=1 done"),
            ("unicode_parameter_name_ending_in_a_credential_word_kept", "GET https://example.com/reports?エラーcode=404&x=1 done", "GET https://example.com/reports?エラーcode=404&x=1 done"),
            ("percent_encoded_key_prefix_in_path", "GET https://example.com/keys/%70hx_fakeSecret123/x done", "GET https://example.com/keys/[REDACTED]/x done"),
            ("bearer_with_encoded_plus_in_url", "GET https://example.com/?h=Bearer%20abc%2Bdef done", "GET https://example.com/?h=[REDACTED] done"),
            ("bearer_token_after_a_short_word_and_plus_in_url", "GET https://example.com/?h=Bearer%20ab+cd3.ef4 done", "GET https://example.com/?h=[REDACTED] done"),
            ("mixed_case_bearer_token_in_prose", "sent Bearer aBcDeFgHiJkLmNoPqRs ok", "sent [REDACTED] ok"),
            ("bearer_search_of_joined_words_kept", "GET https://example.com/search?q=bearer+corporate-bond+fixed_rate done", "GET https://example.com/search?q=bearer+corporate-bond+fixed_rate done"),
            ("bearer_search_of_a_year_kept", "GET https://example.com/search?q=bearer+2026 done", "GET https://example.com/search?q=bearer+2026 done"),
            ("empty", "", ""),
        ];
        for (name, input, expected) in cases {
            let scrubbed = scrub_log_text(input);
            assert_eq!(
                scrub_log_text(expected),
                expected,
                "fixed point case: {name}"
            );
            assert_eq!(scrubbed, expected, "case: {name}");
        }
    }
}
