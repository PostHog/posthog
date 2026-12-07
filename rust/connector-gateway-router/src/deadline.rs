//! The call deadline.
//!
//! A pyarrow Flight server cannot read `grpc-timeout`, so the router turns the
//! caller's budget into an absolute deadline, enforces it itself, and sends the
//! time that is left to the worker both as `grpc-timeout` and as
//! [`DEADLINE_HEADER`].

use std::time::Duration;

use tokio::time::Instant;
use tonic::metadata::MetadataMap;

/// Milliseconds the worker has left for the call, set by the router.
pub const DEADLINE_HEADER: &str = "x-connector-deadline-ms";

const GRPC_TIMEOUT_HEADER: &str = "grpc-timeout";

/// Where the budget of a call came from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BudgetSource {
    GrpcTimeout,
    DeadlineHeader,
    Default,
}

#[derive(Clone, Copy, Debug)]
pub struct DeadlinePolicy {
    /// The budget when the caller sends neither header.
    pub default: Duration,
    /// The largest budget the router accepts from a caller.
    pub max: Duration,
    /// Time kept back from the caller's budget, so the router's
    /// `DEADLINE_EXCEEDED` reaches the caller before its own timer fires.
    pub margin: Duration,
}

impl DeadlinePolicy {
    /// The caller's budget: `grpc-timeout`, then [`DEADLINE_HEADER`], then the
    /// default. A value that does not parse counts as absent. The result is at
    /// most `max`.
    pub fn budget(&self, metadata: &MetadataMap) -> (Duration, BudgetSource) {
        let header = |name: &str| metadata.get(name).and_then(|v| v.to_str().ok());
        let (budget, source) =
            if let Some(d) = header(GRPC_TIMEOUT_HEADER).and_then(parse_grpc_timeout) {
                (d, BudgetSource::GrpcTimeout)
            } else if let Some(d) = header(DEADLINE_HEADER).and_then(parse_deadline_ms) {
                (d, BudgetSource::DeadlineHeader)
            } else {
                (self.default, BudgetSource::Default)
            };
        (budget.min(self.max), source)
    }

    /// The absolute deadline of a call that arrived at `start`.
    pub fn deadline(&self, start: Instant, metadata: &MetadataMap) -> Instant {
        let (budget, _) = self.budget(metadata);
        start + budget.saturating_sub(self.margin)
    }
}

/// Parse a `grpc-timeout` value: at most 8 digits and a unit (`H`, `M`, `S`,
/// `m`, `u` or `n`).
pub fn parse_grpc_timeout(value: &str) -> Option<Duration> {
    let value = value.trim();
    if value.len() < 2 {
        return None;
    }
    let (digits, unit) = value.split_at(value.len() - 1);
    if digits.len() > 8 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let n: u64 = digits.parse().ok()?;
    Some(match unit {
        "H" => Duration::from_secs(n * 3600),
        "M" => Duration::from_secs(n * 60),
        "S" => Duration::from_secs(n),
        "m" => Duration::from_millis(n),
        "u" => Duration::from_micros(n),
        "n" => Duration::from_nanos(n),
        _ => return None,
    })
}

fn parse_deadline_ms(value: &str) -> Option<Duration> {
    value.trim().parse::<u64>().ok().map(Duration::from_millis)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn policy() -> DeadlinePolicy {
        DeadlinePolicy {
            default: Duration::from_secs(30),
            max: Duration::from_secs(120),
            margin: Duration::from_millis(20),
        }
    }

    fn metadata(pairs: &[(&'static str, &str)]) -> MetadataMap {
        let mut md = MetadataMap::new();
        for (k, v) in pairs {
            md.insert(*k, v.parse().unwrap());
        }
        md
    }

    #[test]
    fn test_parse_grpc_timeout() {
        let cases = [
            ("1H", Some(Duration::from_secs(3600))),
            ("2M", Some(Duration::from_secs(120))),
            ("5S", Some(Duration::from_secs(5))),
            ("250m", Some(Duration::from_millis(250))),
            ("30000000u", Some(Duration::from_secs(30))),
            ("7n", Some(Duration::from_nanos(7))),
            ("123456789m", None),
            ("5", None),
            ("S", None),
            ("-5S", None),
            ("5x", None),
            ("", None),
        ];
        for (input, expected) in cases {
            assert_eq!(parse_grpc_timeout(input), expected, "input {input:?}");
        }
    }

    type Headers = &'static [(&'static str, &'static str)];

    #[test]
    fn test_budget_precedence_and_cap() {
        let cases: [(Headers, Duration, BudgetSource); 6] = [
            (
                &[("grpc-timeout", "2S"), (DEADLINE_HEADER, "9000")],
                Duration::from_secs(2),
                BudgetSource::GrpcTimeout,
            ),
            (
                &[(DEADLINE_HEADER, "9000")],
                Duration::from_secs(9),
                BudgetSource::DeadlineHeader,
            ),
            (
                &[("grpc-timeout", "garbage"), (DEADLINE_HEADER, "1500")],
                Duration::from_millis(1500),
                BudgetSource::DeadlineHeader,
            ),
            (
                &[(DEADLINE_HEADER, "soon")],
                Duration::from_secs(30),
                BudgetSource::Default,
            ),
            (&[], Duration::from_secs(30), BudgetSource::Default),
            (
                &[("grpc-timeout", "1H")],
                Duration::from_secs(120),
                BudgetSource::GrpcTimeout,
            ),
        ];
        for (pairs, budget, source) in cases {
            assert_eq!(
                policy().budget(&metadata(pairs)),
                (budget, source),
                "{pairs:?}"
            );
        }
    }

    #[test]
    fn test_deadline_keeps_back_the_margin() {
        let start = Instant::now();
        let deadline = policy().deadline(start, &metadata(&[("grpc-timeout", "1S")]));
        assert_eq!(deadline - start, Duration::from_millis(980));

        let tiny = policy().deadline(start, &metadata(&[("grpc-timeout", "5m")]));
        assert_eq!(tiny, start, "a budget below the margin leaves no time");
    }
}
