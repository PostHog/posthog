use common_log_redaction::{scrub_log_text, scrub_value};
use serde_json::Value;

const CASES: &str = include_str!("../../../../common/log-scrubbing/cases.json");

fn cases(kind: &str) -> Vec<(Value, Value)> {
    let cases: Value = serde_json::from_str(CASES).expect("the shared cases are valid JSON");
    cases[kind]
        .as_array()
        .expect("each kind holds a list of cases")
        .iter()
        .map(|case| (case[0].clone(), case[1].clone()))
        .collect()
}

#[test]
fn scrubs_the_shared_text_cases() {
    let failures: Vec<String> = cases("text")
        .into_iter()
        .filter_map(|(input, expected)| {
            let input = input.as_str().expect("a text case input is a string");
            let scrubbed = scrub_log_text(input);
            (scrubbed != expected.as_str().expect("a text case output is a string"))
                .then(|| format!("{input:?}\n  got      {scrubbed:?}\n  expected {expected}"))
        })
        .collect();
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[test]
fn ends_each_value_where_the_scan_stops() {
    let cases = [
        (
            "GET /a?password=&page=2 done",
            "GET /a?password=&page=2 done",
        ),
        ("password=\"\" next", "password=\"\" next"),
        (
            "auth Bearer%20abc%2Fdef%2B1234567890 done",
            "auth Bearer%20[REDACTED] done",
        ),
        ("Bearer bearer aB0123456789cdef", "Bearer bearer [REDACTED]"),
        (
            "Bearer Abcdefghijklmnopqr done",
            "Bearer Abcdefghijklmnopqr done",
        ),
        ("password: Bearer  ", "password: Bearer  "),
        (
            "Proxy-Authorization: Basic ZmFrZTpmYWtl1",
            "Proxy-Authorization: Basic [REDACTED]",
        ),
        ("x-proxy-cache=on", "x-proxy-cache=on"),
        (
            "请求https://user:fake-pw@example.com/a",
            "请求https://example.com/a",
        ),
        (
            "请求Bearer fake0token0value0x1 done",
            "请求Bearer [REDACTED] done",
        ),
        (
            "GET /cb?state=s;code=fake done",
            "GET /cb?state=s;code=[REDACTED] done",
        ),
        ("GET /cb?state=s&code: 503", "GET /cb?state=s&code: 503"),
        (
            "GET /cb?integration%2Faccess_token=fake done",
            "GET /cb?integration%2Faccess_token=[REDACTED] done",
        ),
        ("x a%2Ctoken=fake", "x a%2Ctoken=fake"),
    ];
    for (input, expected) in cases {
        assert_eq!(scrub_log_text(input), expected, "{input}");
    }
    let longest = format!("x {}_token=", "a".repeat(43));
    assert_eq!(
        scrub_log_text(&format!("{longest}fake1")),
        format!("{longest}[REDACTED]")
    );
    let too_long = format!("x {}_token=fake1", "a".repeat(44));
    assert_eq!(scrub_log_text(&too_long), too_long);
}

#[test]
fn scrubs_the_shared_field_cases() {
    for (input, expected) in cases("fields") {
        assert_eq!(scrub_value("", input.clone()), expected, "{input}");
    }
}
