use std::time::{Duration, Instant};

use common_log_redaction::scrub_log_text;

fn assert_scrubs_within(input: &str, expected: &str, limit: Duration) {
    let started = Instant::now();
    let scrubbed = scrub_log_text(input);
    let elapsed = started.elapsed();
    assert!(elapsed < limit, "{elapsed:?} for {}", &input[..20]);
    assert!(
        scrubbed == expected,
        "{}",
        &scrubbed[..40.min(scrubbed.len())]
    );
}

#[test]
fn scrubs_adversarial_text_in_linear_time() {
    let inputs = [
        "abcdefghij".repeat(10_000),
        "a-".repeat(50_000),
        format!("token{}x", " ".repeat(50_000)),
    ];
    for input in inputs {
        assert_scrubs_within(&input, &input, Duration::from_millis(100));
    }
}

#[test]
fn scrubs_chains_of_rejected_candidates_in_linear_time() {
    let limit = Duration::from_secs(2);
    for input in [
        "a=".repeat(10_000),
        "a=a?".repeat(5_000),
        "bearer+".repeat(15_000),
    ] {
        assert_scrubs_within(&input, &input, limit);
    }
    assert_scrubs_within(&"password=".repeat(2_000), "password=[REDACTED]", limit);
    let token = format!("Bearer {}", "aB1".repeat(7_000));
    assert_scrubs_within(&token, "Bearer [REDACTED]", limit);
}
