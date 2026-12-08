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
    cell::{Cell, RefCell},
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Arc, LazyLock},
    time::Duration,
};

use common_types::TeamId;
use hogvm::VmError;
use moka::sync::Cache;
use serde_json::json;
use uuid::Uuid;

use crate::metric_consts::{RULE_FAILURES, RULE_PANICS};

fn report_window() -> Cache<Uuid, ()> {
    Cache::builder()
        .max_capacity(10_000)
        .time_to_live(Duration::from_secs(60))
        .build()
}

static RECENTLY_REPORTED_PANICS: LazyLock<Cache<Uuid, ()>> = LazyLock::new(report_window);
static RECENTLY_REPORTED_FAILURES: LazyLock<Cache<Uuid, ()>> = LazyLock::new(report_window);

fn first_panic_in_report_window(rule_id: Uuid) -> bool {
    RECENTLY_REPORTED_PANICS
        .entry(rule_id)
        .or_insert(())
        .is_fresh()
}

fn report_failure(rule_kind: &'static str, rule_id: Uuid, team_id: TeamId, error: &VmError) {
    metrics::counter!(RULE_FAILURES, "kind" => rule_kind).increment(1);
    let first_in_window = RECENTLY_REPORTED_FAILURES
        .entry(rule_id)
        .or_insert(())
        .is_fresh();
    if first_in_window {
        // The message of an error can quote event data, so the log names only the variant.
        let described = format!("{error:?}");
        tracing::warn!(
            %rule_id,
            %team_id,
            rule_kind,
            error = described.split('(').next().unwrap_or_default(),
            "rule failed on an event, skipping it for that event"
        );
    }
}

thread_local! {
    static CONTAINING_RULE_PANIC: Cell<bool> = const { Cell::new(false) };
    static CONTAINED_PANIC_LOCATION: RefCell<Option<String>> = const { RefCell::new(None) };
}

/// The earlier panic hook flushes telemetry on the panicking thread and waits for it. A panic that
/// `contain_panics` catches must not hold an ingestion worker that long. Install this hook last.
pub fn install_panic_hook() {
    let previous_hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |panic_info| {
        if CONTAINING_RULE_PANIC.try_with(Cell::get).unwrap_or(false) {
            let location = panic_info.location().map(ToString::to_string);
            let _ = CONTAINED_PANIC_LOCATION.try_with(|slot| *slot.borrow_mut() = location);
        } else {
            previous_hook(panic_info);
        }
    }));
}

#[derive(Debug, thiserror::Error)]
#[error("Rule panicked at {}", .location.as_deref().unwrap_or("an unknown location"))]
struct RulePanic {
    message: String,
    location: Option<String>,
}

fn catch_panic<T>(evaluate: impl FnOnce() -> T) -> Result<T, RulePanic> {
    CONTAINING_RULE_PANIC.set(true);
    let outcome = catch_unwind(AssertUnwindSafe(evaluate));
    CONTAINING_RULE_PANIC.set(false);
    outcome.map_err(|panic| RulePanic {
        message: panic
            .downcast_ref::<&str>()
            .map(|s| s.to_string())
            .or_else(|| panic.downcast_ref::<String>().cloned())
            .unwrap_or_else(|| "unknown panic".to_string()),
        location: CONTAINED_PANIC_LOCATION.take(),
    })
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
    let evaluate =
        || evaluate().inspect_err(|error| report_failure(rule_kind, rule_id, team_id, error));
    catch_panic(evaluate).unwrap_or_else(|panic| {
        metrics::counter!(RULE_PANICS, "kind" => rule_kind).increment(1);
        let message = panic.message.clone();
        if first_panic_in_report_window(rule_id) {
            // The panic message can quote event data, so the log and the report carry the panic location instead.
            tracing::error!(
                %rule_id,
                %team_id,
                rule_kind,
                location = panic.location.as_deref().unwrap_or("unknown"),
                "rule panicked on an event, skipping it for that event"
            );
            if tokio::runtime::Handle::try_current().is_ok() {
                common_posthog::capture_exception(
                    Arc::new(panic),
                    [
                        ("rule_id", json!(rule_id)),
                        ("rule_kind", json!(rule_kind)),
                        ("team_id", json!(team_id)),
                    ],
                );
            }
        }
        Err(VmError::Panicked(message))
    })
}

#[cfg(test)]
mod test {
    use std::{
        panic::{catch_unwind, set_hook, take_hook},
        sync::{Arc, Mutex},
        thread::{self, ThreadId},
    };

    use hogvm::VmError;
    use uuid::Uuid;

    use super::{catch_panic, contain_panics, first_panic_in_report_window, install_panic_hook};

    #[test]
    fn a_panic_during_evaluation_becomes_a_panicked_error() {
        let result: Result<bool, VmError> =
            contain_panics("grouping", Uuid::new_v4(), 1, || panic!("bad format"));

        assert!(matches!(result, Err(VmError::Panicked(message)) if message == "bad format"));
    }

    #[test]
    fn a_rule_reports_its_panic_once_per_window() {
        let rule_id = Uuid::new_v4();

        assert!(first_panic_in_report_window(rule_id));
        assert!(!first_panic_in_report_window(rule_id));
        assert!(first_panic_in_report_window(Uuid::new_v4()));
    }

    #[test]
    fn a_contained_panic_skips_the_earlier_hook_and_keeps_its_location() {
        let threads_seen_by_earlier_hook: Arc<Mutex<Vec<ThreadId>>> = Arc::default();
        let seen = threads_seen_by_earlier_hook.clone();
        let original_hook = take_hook();
        set_hook(Box::new(move |panic_info| {
            seen.lock().unwrap().push(thread::current().id());
            original_hook(panic_info);
        }));
        install_panic_hook();
        let seen_this_thread = || {
            threads_seen_by_earlier_hook
                .lock()
                .unwrap()
                .contains(&thread::current().id())
        };

        let contained = catch_panic(|| panic!("contained")).unwrap_err();

        assert!(!seen_this_thread());
        let report = contained.to_string();
        assert!(report.contains("rules/mod.rs") && !report.contains("contained"));

        assert!(catch_unwind(|| panic!("not contained")).is_err());

        assert!(seen_this_thread());
    }
}
