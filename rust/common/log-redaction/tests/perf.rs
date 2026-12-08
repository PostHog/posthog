use std::time::{Duration, Instant};

use common_log_redaction::scrub_log_text;

fn assert_scrubs_within(input: &str, expected: &str, limit: Duration) {
    scrub_log_text("https://u:p@example.com password=x Bearer x ghp_x");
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
    assert_scrubs_within(
        &format!("Cookie: {}", "a=b; ".repeat(10_000)),
        "Cookie: [REDACTED]",
        limit,
    );
    assert_scrubs_within(
        &format!("/x?{}", "cookie=a&".repeat(8_000)),
        &format!("/x?{}", "cookie=[REDACTED]&".repeat(8_000)),
        limit,
    );
    assert_scrubs_within(&"cookie=a;".repeat(5_000), "cookie=[REDACTED]", limit);
    let token = format!("Bearer {}", "aB1".repeat(7_000));
    assert_scrubs_within(&token, "Bearer [REDACTED]", limit);
    let spaces = " ".repeat(50_000);
    assert_scrubs_within(
        &format!("token{spaces}= x"),
        &format!("token{spaces}= [REDACTED]"),
        limit,
    );
}

fn fastest_of_three(input: &str) -> Duration {
    scrub_log_text("https://u:p@example.com password=x Bearer x ghp_x");
    (0..3)
        .map(|_| {
            let started = Instant::now();
            scrub_log_text(input);
            started.elapsed()
        })
        .min()
        .expect("three runs")
}

#[test]
fn scrubbing_time_grows_linearly_with_chain_length() {
    for unit in [
        "a=",
        "a=a?",
        "bearer+",
        "password=",
        "Bearer aB1",
        "authorization=a  ",
        "a=\"x\"'Cookie:y;",
    ] {
        let short = fastest_of_three(&unit.repeat(2_000));
        let long = fastest_of_three(&unit.repeat(8_000));
        assert!(
            long < short * 8 + Duration::from_millis(5),
            "{unit}: {short:?} for 2000 repeats, {long:?} for 8000"
        );
    }
}
