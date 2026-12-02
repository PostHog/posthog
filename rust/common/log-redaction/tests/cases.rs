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
fn scrubs_the_shared_field_cases() {
    for (input, expected) in cases("fields") {
        assert_eq!(scrub_value("", input.clone()), expected, "{input}");
    }
}
