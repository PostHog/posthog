use common_log_redaction::scrub_log_text;
use proptest::prelude::*;
use proptest::sample::select;
use regex::Regex;
use std::sync::LazyLock;

const SAFE_WORDS: &[&str] = &[
    "Function",
    "completed",
    "in",
    "12ms.",
    "Sync:",
    "Mem:",
    "0.17kb.",
    "Ops:",
    "28.",
    "Event:",
    "token",
    "tokens",
    "key",
    "secret",
    "password",
    "skip",
    "task-0123abcdef",
    "Bearer header",
    "Bearer authentication-required",
    "risk-assessment-weekly",
    "ghost_user",
    "phase_2",
    "phc_fakePublicKey123",
    "someone@example.com",
    r#"{"status":200,"ok":true}"#,
    "[1,2,3]",
    "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b",
    "2026-12-01T12:00:00.000Z",
    "/app/src/utils.rs:12:5",
    "at",
    "TypeError:",
    "(reading",
    "'url')",
    "café",
    "日本語",
    "🦔",
    "a=1&b=2",
    "%20",
    "user:name",
    "\\n",
    "\"quoted\"",
];

const SAFE_URL_SCHEMES: &[&str] = &["http", "https", "ws", "wss", "postgres", "redis"];
const SAFE_PARAM_NAMES: &[&str] = &[
    "page",
    "event",
    "utm_source",
    "q",
    "limit",
    "id",
    "distinct_id",
    "tokenize",
    "keys",
];
const SEPARATORS: &[&str] = &[" ", ", ", "\n", "'", " | "];

const CREDENTIAL_URLS: &[(&str, &str)] = &[
    (
        "https://user:hunter2@example.com/a",
        "https://example.com/a",
    ),
    (
        "https://example.com/cb?code=fake&state=s",
        "https://example.com/cb?code=[REDACTED]&state=s",
    ),
    (
        "https://example.com/?personal_api_key=phx_fakeSecret123&event=signup",
        "https://example.com/?personal_api_key=[REDACTED]&event=signup",
    ),
    (
        "redis://:fake@example.com:6379/0",
        "redis://example.com:6379/0",
    ),
];

const CHAOS_ALPHABET: &str = "abcdefxyzABCDEXYZ0123456789 :/?&=#@%._-+'\"[]{}()<>\n\t";

fn safe_url() -> impl Strategy<Value = String> {
    (
        select(SAFE_URL_SCHEMES),
        "[a-zA-Z0-9]{3}",
        proptest::option::of(0u16..),
        proptest::collection::vec("[a-zA-Z0-9]{1,8}", 0..4),
        proptest::collection::vec((select(SAFE_PARAM_NAMES), "[a-zA-Z0-9]{0,9}"), 0..4),
    )
        .prop_map(|(scheme, host, port, path, params)| {
            let port = port.map_or(String::new(), |port| format!(":{port}"));
            let path: String = path.iter().map(|segment| format!("/{segment}")).collect();
            let params: Vec<String> = params
                .iter()
                .map(|(name, value)| format!("{name}={value}"))
                .collect();
            let query = if params.is_empty() {
                String::new()
            } else {
                format!("?{}", params.join("&"))
            };
            format!("{scheme}://{host}.example.com{port}{path}{query}")
        })
}

static QUOTED_USER_WITH_PASSWORD: LazyLock<Regex> = LazyLock::new(|| {
    let span = r#"[^\s"<>`]*"#;
    Regex::new(&format!(
        r":[/\\]{{2}}(?:{span}'{span}:|{span}:{span}'){span}@"
    ))
    .unwrap()
});

fn safe_text() -> impl Strategy<Value = String> {
    let part = prop_oneof![4 => select(SAFE_WORDS).prop_map(str::to_owned), 1 => safe_url()];
    (proptest::collection::vec(part, 1..12), select(SEPARATORS))
        .prop_map(|(parts, separator)| parts.join(separator))
        .prop_filter("a quoted user name with a password is user info", |text| {
            !QUOTED_USER_WITH_PASSWORD.is_match(text)
        })
}

fn chaos_text() -> impl Strategy<Value = String> {
    let alphabet: Vec<char> = CHAOS_ALPHABET.chars().collect();
    proptest::collection::vec(select(alphabet), 0..80).prop_map(|chars| chars.into_iter().collect())
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 256,
        max_shrink_iters: 256,
        ..ProptestConfig::default()
    })]

    #[test]
    fn keeps_text_without_credentials(text in safe_text()) {
        prop_assert_eq!(scrub_log_text(&text), text.as_str());
    }

    #[test]
    fn keeps_the_text_around_a_credential_url(
        before in safe_text(),
        (url, scrubbed) in select(CREDENTIAL_URLS),
        after in safe_text(),
    ) {
        let line = format!("{before} {url} {after}");
        let expected = format!("{before} {scrubbed} {after}");
        prop_assert_eq!(scrub_log_text(&line), expected.as_str());
    }

    #[test]
    fn is_stable_on_random_noise(text in chaos_text()) {
        let once = scrub_log_text(&text).into_owned();
        prop_assert_eq!(scrub_log_text(&once), once.as_str());
        let has_url_or_key_prefix =
            Regex::new(r"(?i):[/\\]{2}|ph[sxarhe]_|gh[pousr]_|github_pat_|sk-|xox[bpa]-|xapp-|bearer[\s+%]")
                .unwrap()
                .is_match(&text);
        if !has_url_or_key_prefix {
            prop_assert_eq!(once, text);
        }
    }
}
