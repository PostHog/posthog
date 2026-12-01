//! A time budget for each `/process` batch.
//!
//! The exception pipeline runs each stage over the whole batch before the next stage starts, so a
//! check at each stage boundary finds the stage that was running when the budget ran out. Linking
//! counts the events that get an issue after the budget ran out.
//!
//! In `shadow` mode the budget only measures, on every batch. In `enforce` mode it applies to
//! main-lane batches only. At the deadline, every event that has not taken its Linking connection
//! is given back as `retry` / `deadline_exceeded`, and Node sends it to the overflow lane.
//! Resolution and Grouping only read or write cache rows, so they are cut part way. An event that
//! holds its Linking connection runs to the end, because the create path produces to Kafka before
//! it commits.

use std::{
    future::Future,
    time::{Duration, Instant},
};

use common_ingestion_response::codes::DEADLINE_EXCEEDED;

use crate::{
    error::{EventError, UnhandledError},
    metric_consts::{MAIN_LANE_BUDGET_EXCEEDED, MAIN_LANE_BUDGET_UNFINISHED_EVENTS, SHED_EVENTS},
    modes::processing::{
        config::{parse_shedding_mode, ProcessingConfig, SheddingMode},
        lane::Lane,
    },
    types::batch::Batch,
};

const SHED_MESSAGE: &str =
    "the main lane batch budget ran out before the event took its database connection";

#[derive(Clone, Copy, Debug)]
pub struct MainLaneBudget {
    pub budget: Duration,
    pub mode: SheddingMode,
}

pub fn budget_from_config(
    config: &ProcessingConfig,
) -> Result<Option<MainLaneBudget>, UnhandledError> {
    let Some(mode) = parse_shedding_mode(
        "CYMBAL_MAIN_LANE_BUDGET_MODE",
        &config.main_lane_budget_mode,
    )?
    else {
        return Ok(None);
    };
    if config.main_lane_budget_ms == 0 {
        return Err(UnhandledError::Other(
            "CYMBAL_MAIN_LANE_BUDGET_MS must be at least 1".to_string(),
        ));
    }
    Ok(Some(MainLaneBudget {
        budget: Duration::from_millis(config.main_lane_budget_ms),
        mode,
    }))
}

pub struct BatchBudget {
    deadline: Option<Instant>,
    enforce: bool,
    exceeded: bool,
}

impl BatchBudget {
    pub fn start(budget: Option<MainLaneBudget>, lane: Option<Lane>) -> Self {
        Self::start_at(budget, lane, now())
    }

    fn start_at(budget: Option<MainLaneBudget>, lane: Option<Lane>, now: Instant) -> Self {
        let budget = budget.filter(|b| b.mode == SheddingMode::Shadow || lane == Some(Lane::Main));
        Self {
            deadline: budget.map(|b| now + b.budget),
            enforce: budget.is_some_and(|b| b.mode == SheddingMode::Enforce),
            exceeded: false,
        }
    }

    pub fn deadline(&self) -> Option<Instant> {
        self.deadline
    }

    pub fn shed_deadline(&self) -> Option<Instant> {
        self.deadline.filter(|_| self.enforce)
    }

    /// Runs a stage that only reads or writes cache rows, so dropping it part way leaves nothing
    /// half done.
    pub async fn run_cuttable_stage<I, O, Fut>(
        &mut self,
        stage: &'static str,
        batch: Batch<Result<I, EventError>>,
        run: impl FnOnce(Batch<Result<I, EventError>>) -> Fut,
    ) -> Result<Batch<Result<O, EventError>>, UnhandledError>
    where
        Fut: Future<Output = Result<Batch<Result<O, EventError>>, UnhandledError>>,
    {
        // A batch with no live event has nothing to shed, which is every batch of a hot team.
        let shed_deadline = self
            .shed_deadline()
            .filter(|_| batch.inner_ref().iter().any(Result::is_ok));
        let result = match shed_deadline {
            None => run(batch).await,
            Some(deadline) => {
                let failures: Vec<Option<EventError>> = batch
                    .inner_ref()
                    .iter()
                    .map(|item| item.as_ref().err().cloned())
                    .collect();
                let finished = finish_before(deadline, run(batch)).await;
                finished.unwrap_or_else(|| Ok(shed_unfinished(stage, failures)))
            }
        };
        self.end_stage(stage, result)
    }

    /// Checks the budget after a stage and hands back the stage's result, so a stage that fails
    /// is checked too.
    pub fn end_stage<T>(&mut self, stage: &'static str, result: T) -> T {
        if self.deadline.is_some() && !self.exceeded && self.ran_out_at(now()) {
            metrics::counter!(MAIN_LANE_BUDGET_EXCEEDED, "stage" => stage).increment(1);
        }
        result
    }

    /// True only at the first stage boundary after the deadline.
    fn ran_out_at(&mut self, now: Instant) -> bool {
        if self.exceeded || !is_spent(self.deadline, now) {
            return false;
        }
        self.exceeded = true;
        true
    }
}

fn shed_unfinished<O>(
    stage: &'static str,
    failures: Vec<Option<EventError>>,
) -> Batch<Result<O, EventError>> {
    let shed = failures.iter().filter(|failure| failure.is_none()).count();
    metrics::counter!(SHED_EVENTS, "stage" => stage, "code" => DEADLINE_EXCEEDED)
        .increment(shed as u64);
    Batch::from(
        failures
            .into_iter()
            .map(|failure| {
                Err(failure.unwrap_or_else(|| EventError::shed(DEADLINE_EXCEEDED, SHED_MESSAGE)))
            })
            .collect::<Vec<_>>(),
    )
}

/// An event with no connection at the deadline has written nothing, so it is shed.
pub async fn acquire_before<T>(
    deadline: Option<Instant>,
    acquire: impl Future<Output = Result<T, sqlx::Error>>,
) -> Result<T, UnhandledError> {
    let Some(deadline) = deadline else {
        return Ok(acquire.await?);
    };
    match finish_before(deadline, acquire).await {
        Some(result) => Ok(result?),
        None => Err(deadline_exceeded()),
    }
}

/// `timeout_at` polls the future once before it checks the timer, so a future that is ready at
/// once would still run after the deadline. Checking first keeps a spent budget from starting work.
pub async fn finish_before<F: Future>(deadline: Instant, work: F) -> Option<F::Output> {
    if is_spent(Some(deadline), now()) {
        return None;
    }
    tokio::time::timeout_at(deadline.into(), work).await.ok()
}

pub fn shed_if_spent(deadline: Option<Instant>) -> Result<(), UnhandledError> {
    if is_spent(deadline, now()) {
        return Err(deadline_exceeded());
    }
    Ok(())
}

fn deadline_exceeded() -> UnhandledError {
    UnhandledError::Shed {
        code: DEADLINE_EXCEEDED,
        message: SHED_MESSAGE,
    }
}

pub fn record_linked_event(deadline: Option<Instant>) {
    if deadline.is_some() && is_spent(deadline, now()) {
        metrics::counter!(MAIN_LANE_BUDGET_UNFINISHED_EVENTS).increment(1);
    }
}

// Reads the clock that `timeout_at` waits on, so a deadline check and the timer always agree.
pub fn now() -> Instant {
    tokio::time::Instant::now().into_std()
}

fn is_spent(deadline: Option<Instant>, now: Instant) -> bool {
    deadline.is_some_and(|deadline| now >= deadline)
}

#[cfg(test)]
mod tests {
    use uuid::Uuid;

    use super::*;

    const BUDGET: Duration = Duration::from_millis(100);

    #[test]
    fn the_first_boundary_after_the_deadline_names_the_stage_once() {
        let start = Instant::now();
        let mut budget = BatchBudget::start_at(Some(budget(SheddingMode::Shadow)), None, start);

        assert!(!budget.ran_out_at(start + BUDGET / 2));
        assert!(budget.ran_out_at(start + BUDGET));
        assert!(
            !budget.ran_out_at(start + BUDGET * 2),
            "a batch reported its budget twice"
        );
    }

    #[test]
    fn a_batch_without_a_budget_never_reports() {
        let start = Instant::now();
        let mut budget = BatchBudget::start_at(None, None, start);

        assert!(!budget.ran_out_at(start + BUDGET * 100));
    }

    // Tokio's paused clock moves straight to the next timer, so a stage that never finishes meets
    // the deadline at once.
    #[tokio::test(start_paused = true)]
    async fn an_enforcing_main_lane_budget_sheds_the_events_a_cut_stage_held() {
        let earlier = EventError::EmptyExceptionList(Uuid::nil());
        let mut budget = BatchBudget::start(Some(budget(SheddingMode::Enforce)), Some(Lane::Main));

        let batch = Batch::from(vec![Ok(1), Err(earlier.clone())]);
        let cut: Batch<Result<u8, _>> = budget
            .run_cuttable_stage("resolution", batch, |_| std::future::pending())
            .await
            .unwrap();
        let not_started: Batch<Result<u8, _>> = budget
            .run_cuttable_stage("grouping", Batch::from(vec![Ok(2)]), |batch| async {
                Ok(batch)
            })
            .await
            .unwrap();

        let shed = EventError::shed(DEADLINE_EXCEEDED, SHED_MESSAGE);
        assert_eq!(Vec::from(cut), vec![Err(shed.clone()), Err(earlier)]);
        assert_eq!(
            Vec::from(not_started),
            vec![Err(shed)],
            "a stage started after the deadline"
        );
    }

    #[tokio::test(start_paused = true)]
    async fn only_an_enforcing_main_lane_budget_cuts_a_slow_stage() {
        for (config, lane) in [
            (budget(SheddingMode::Shadow), Some(Lane::Main)),
            (budget(SheddingMode::Enforce), Some(Lane::Overflow)),
            (budget(SheddingMode::Enforce), None),
        ] {
            let mut budget = BatchBudget::start(Some(config), lane);

            let finished: Batch<Result<u8, EventError>> = budget
                .run_cuttable_stage("resolution", Batch::from(vec![Ok(1)]), |batch| async {
                    tokio::time::sleep(BUDGET * 2).await;
                    Ok(batch)
                })
                .await
                .unwrap();

            assert_eq!(Vec::from(finished), vec![Ok(1)], "lane {lane:?}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_connection_not_taken_by_the_deadline_is_shed() {
        let deadline = now() + BUDGET;

        let waited = acquire_before(Some(deadline), std::future::pending::<Result<(), _>>()).await;
        let unbounded = acquire_before(None, async { Ok(()) }).await;

        assert!(matches!(
            waited,
            Err(UnhandledError::Shed {
                code: DEADLINE_EXCEEDED,
                ..
            })
        ));
        assert!(unbounded.is_ok());
    }

    fn budget(mode: SheddingMode) -> MainLaneBudget {
        MainLaneBudget {
            budget: BUDGET,
            mode,
        }
    }
}
