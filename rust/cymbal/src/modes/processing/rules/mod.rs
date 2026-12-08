//! Per-team rule kinds the processing pipeline evaluates: assignment,
//! suppression, spike-alerting, and grouping (custom fingerprints). Cached
//! together by `crate::modes::processing::teams::TeamManager`.

pub mod assignment;
pub mod bypass;
pub mod grouping;
pub mod rate_limit;
pub mod severity;
pub mod spike;
pub mod suppression;

use std::{
    panic::{catch_unwind, AssertUnwindSafe},
    sync::LazyLock,
    time::Duration,
};

use common_types::TeamId;
use hogvm::VmError;
use moka::sync::Cache;
use uuid::Uuid;

use crate::metric_consts::RULE_PANICS;

/// A rule that panics on every event would otherwise write one log line per event. The counter
/// still records every panic.
static RECENTLY_LOGGED_PANICS: LazyLock<Cache<Uuid, ()>> = LazyLock::new(|| {
    Cache::builder()
        .max_capacity(10_000)
        .time_to_live(Duration::from_secs(60))
        .build()
});

fn first_panic_in_log_window(rule_id: Uuid) -> bool {
    RECENTLY_LOGGED_PANICS
        .entry(rule_id)
        .or_insert(())
        .is_fresh()
}

/// Rules run inline in a request that carries the events of several teams, so a panic in one rule must not
/// fail the request. The panic can come from the data of one event, so it becomes `VmError::Panicked`, which the
/// caller treats as a failure of that event and not of the rule.
pub(crate) fn contain_panics<T>(
    rule_kind: &'static str,
    rule_id: Uuid,
    team_id: TeamId,
    evaluate: impl FnOnce() -> Result<T, VmError>,
) -> Result<T, VmError> {
    catch_unwind(AssertUnwindSafe(evaluate)).unwrap_or_else(|panic| {
        let message = panic
            .downcast_ref::<&str>()
            .map(|s| s.to_string())
            .or_else(|| panic.downcast_ref::<String>().cloned())
            .unwrap_or_else(|| "unknown panic".to_string());
        metrics::counter!(RULE_PANICS, "kind" => rule_kind).increment(1);
        if first_panic_in_log_window(rule_id) {
            tracing::error!(
                %rule_id,
                %team_id,
                rule_kind,
                message,
                "rule panicked on an event, skipping it for that event"
            );
        }
        Err(VmError::Panicked(message))
    })
}

#[cfg(test)]
mod test {
    use hogvm::VmError;
    use uuid::Uuid;

    use super::{contain_panics, first_panic_in_log_window};

    #[test]
    fn a_panic_during_evaluation_becomes_a_panicked_error() {
        let result: Result<bool, VmError> =
            contain_panics("grouping", Uuid::new_v4(), 1, || panic!("bad format"));

        assert!(matches!(result, Err(VmError::Panicked(message)) if message == "bad format"));
    }

    #[test]
    fn a_rule_logs_its_panic_once_per_window() {
        let rule_id = Uuid::new_v4();

        assert!(first_panic_in_log_window(rule_id));
        assert!(!first_panic_in_log_window(rule_id));
        assert!(first_panic_in_log_window(Uuid::new_v4()));
    }
}
