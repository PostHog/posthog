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

use std::panic::{catch_unwind, AssertUnwindSafe};

use hogvm::VmError;

/// Rules run inline in a request that carries the events of several teams, so a panic in one rule must not
/// fail the request. The panic can come from the data of one event, so it becomes `VmError::Panicked`, which the
/// caller treats as a failure of that event and not of the rule.
pub(crate) fn contain_panics<T>(
    evaluate: impl FnOnce() -> Result<T, VmError>,
) -> Result<T, VmError> {
    catch_unwind(AssertUnwindSafe(evaluate)).unwrap_or_else(|panic| {
        let message = panic
            .downcast_ref::<&str>()
            .map(|s| s.to_string())
            .or_else(|| panic.downcast_ref::<String>().cloned())
            .unwrap_or_else(|| "unknown panic".to_string());
        Err(VmError::Panicked(message))
    })
}

#[cfg(test)]
mod test {
    use hogvm::VmError;

    use super::contain_panics;

    #[test]
    fn a_panic_during_evaluation_becomes_a_panicked_error() {
        let result: Result<bool, VmError> = contain_panics(|| panic!("bad format"));

        assert!(matches!(result, Err(VmError::Panicked(message)) if message == "bad format"));
    }
}
