use std::time::{Duration, Instant};

use common_log_redaction::scrub_log_text;

#[test]
fn scrubs_adversarial_text_in_linear_time() {
    let inputs = [
        "abcdefghij".repeat(10_000),
        "a-".repeat(50_000),
        format!("token{}x", " ".repeat(50_000)),
    ];
    for input in inputs {
        let started = Instant::now();
        scrub_log_text(&input);
        let elapsed = started.elapsed();
        assert!(
            elapsed < Duration::from_millis(100),
            "{elapsed:?} for {}",
            &input[..20]
        );
    }
}
