use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Instant;

use common_kafka_consumer::{Charge, TopicPartition};
use metrics::{counter, gauge, histogram};
use tracing::info;

use super::{Admission, HandedOut, Pause, Resume};
use crate::partition_budget::{BudgetLimits, Outstanding, PauseCause};

const PAUSED_PARTITIONS: &str = "ingestion_consumer_budget_paused_partitions";
const PAUSES: &str = "ingestion_consumer_budget_pauses_total";
const SPAN_PAUSES: &str = "ingestion_consumer_span_pauses_total";
const PAUSE_SECONDS: &str = "ingestion_consumer_budget_pause_seconds";

type Clock = Arc<dyn Fn() -> Instant + Send + Sync>;

/// A paused partition keeps its last outstanding charge, because a resume
/// needs both charges and each event that can resume it reports only the one
/// it changes: a completion changes the open charge, and a hand-out changes
/// the uncommitted charge.
struct Paused {
    since: Instant,
    outstanding: Outstanding,
    /// A budget pause becomes a span pause when its open charge is back under
    /// the budget and the span still holds it, so that the span pause counter
    /// shows every pause the span keeps.
    held_by: PauseCause,
}

pub(crate) struct PartitionBudget {
    limits: BudgetLimits,
    paused: Mutex<HashMap<TopicPartition, Paused>>,
    clock: Clock,
}

impl PartitionBudget {
    pub(super) fn new(limits: BudgetLimits) -> Self {
        Self::with_clock(limits, Arc::new(Instant::now))
    }

    fn with_clock(limits: BudgetLimits, clock: Clock) -> Self {
        gauge!(PAUSED_PARTITIONS).set(0.0);
        Self {
            limits,
            paused: Mutex::new(HashMap::new()),
            clock,
        }
    }

    fn resume(
        &self,
        paused: &mut HashMap<TopicPartition, Paused>,
        topic_partition: &TopicPartition,
    ) {
        if let Some(partition) = paused.remove(topic_partition) {
            record_pause(partition.since, (self.clock)());
            log_transition(topic_partition, "resume", partition.outstanding);
        }
    }
}

impl Admission for PartitionBudget {
    fn charged(
        &self,
        topic_partition: &TopicPartition,
        outstanding: impl Into<Outstanding>,
    ) -> Option<Pause> {
        let outstanding = outstanding.into();
        let mut paused = self.paused.lock().unwrap();
        if let Some(partition) = paused.get_mut(topic_partition) {
            partition.outstanding = outstanding;
            return None;
        }
        let cause = self.limits.pause_cause(outstanding)?;
        paused.insert(
            topic_partition.clone(),
            Paused {
                since: (self.clock)(),
                outstanding,
                held_by: cause,
            },
        );
        gauge!(PAUSED_PARTITIONS).set(paused.len() as f64);
        count_pause(topic_partition, cause);
        let transition = match cause {
            PauseCause::Budget => "pause",
            PauseCause::Span => "span_pause",
        };
        log_transition(topic_partition, transition, outstanding);
        Some(Pause)
    }

    /// Without a span a completion never resumes a partition, because the
    /// budget then bounds the uncommitted charge and a completion does not
    /// change it.
    fn completed(&self, topic_partition: &TopicPartition, open: Charge) -> Option<Resume> {
        if !self.limits.has_span() {
            return None;
        }
        let mut paused = self.paused.lock().unwrap();
        let partition = paused.get_mut(topic_partition)?;
        partition.outstanding.open = open;
        if !self.limits.resumes_with(partition.outstanding) {
            if partition.held_by == PauseCause::Budget && self.limits.resumes(open) {
                partition.held_by = PauseCause::Span;
                count_pause(topic_partition, PauseCause::Span);
                log_transition(topic_partition, "span_hold", partition.outstanding);
            }
            return None;
        }
        self.resume(&mut paused, topic_partition);
        gauge!(PAUSED_PARTITIONS).set(paused.len() as f64);
        Some(Resume)
    }

    fn handed_out(&self, handed_out: &HashMap<TopicPartition, HandedOut>) -> Vec<TopicPartition> {
        let mut paused = self.paused.lock().unwrap();
        let mut resume = Vec::new();
        for (topic_partition, handed_out) in handed_out {
            let Some(partition) = paused.get_mut(topic_partition) else {
                continue;
            };
            partition.outstanding.uncommitted = handed_out.remaining.charge;
            if self.limits.resumes_with(partition.outstanding) {
                self.resume(&mut paused, topic_partition);
                resume.push(topic_partition.clone());
            }
        }
        if !resume.is_empty() {
            gauge!(PAUSED_PARTITIONS).set(paused.len() as f64);
        }
        resume
    }

    fn forget_partitions(&self, topic_partitions: &[TopicPartition]) {
        let mut paused = self.paused.lock().unwrap();
        for topic_partition in topic_partitions {
            if let Some(partition) = paused.remove(topic_partition) {
                record_pause(partition.since, (self.clock)());
            }
        }
        gauge!(PAUSED_PARTITIONS).set(paused.len() as f64);
    }
}

fn count_pause(topic_partition: &TopicPartition, cause: PauseCause) {
    let topic: Arc<str> = Arc::from(topic_partition.topic.as_str());
    let partition: Arc<str> = Arc::from(topic_partition.partition.to_string());
    let pauses = match cause {
        PauseCause::Budget => PAUSES,
        PauseCause::Span => SPAN_PAUSES,
    };
    counter!(pauses, "topic" => topic, "partition" => partition).increment(1);
}

fn record_pause(paused_at: Instant, ended_at: Instant) {
    histogram!(PAUSE_SECONDS).record(ended_at.saturating_duration_since(paused_at).as_secs_f64());
}

fn log_transition(topic_partition: &TopicPartition, transition: &str, outstanding: Outstanding) {
    info!(
        topic = %topic_partition.topic,
        partition = topic_partition.partition,
        open_events = outstanding.open.events,
        open_bytes = outstanding.open.bytes,
        uncommitted_events = outstanding.uncommitted.events,
        uncommitted_bytes = outstanding.uncommitted.bytes,
        transition,
        "Partition budget"
    );
}

#[cfg(test)]
mod tests {
    use std::num::NonZeroU64;
    use std::time::Duration;

    use common_kafka_consumer::{Held, Offset};
    use metrics_util::debugging::{DebugValue, DebuggingRecorder, Snapshotter};

    use super::*;

    fn p0() -> TopicPartition {
        TopicPartition::new("events", 0)
    }

    fn p1() -> TopicPartition {
        TopicPartition::new("events", 1)
    }

    fn events(events: u64) -> Charge {
        Charge { events, bytes: 0 }
    }

    fn budget_of_10_events_resuming_under_8() -> PartitionBudget {
        PartitionBudget::new(
            BudgetLimits::new(NonZeroU64::new(10), None, 0.8).expect("valid limits"),
        )
    }

    #[rstest::rstest]
    #[case::below_the_limit(9, None)]
    #[case::at_the_limit(10, Some(Pause))]
    fn a_charge_pauses_a_partition_that_reaches_its_limit(
        #[case] uncommitted: u64,
        #[case] expected: Option<Pause>,
    ) {
        assert_eq!(
            budget_of_10_events_resuming_under_8().charged(&p0(), events(uncommitted)),
            expected
        );
    }

    #[test]
    fn a_paused_partition_pauses_once() {
        let budget = budget_of_10_events_resuming_under_8();
        assert_eq!(budget.charged(&p0(), events(10)), Some(Pause));

        assert_eq!(budget.charged(&p0(), events(12)), None);
    }

    fn handed_out(remaining_events: u64) -> HandedOut {
        HandedOut {
            offset: Offset(1),
            remaining: Held {
                offsets: remaining_events as usize,
                charge: events(remaining_events),
            },
        }
    }

    fn hand_out_leaving(budget: &PartitionBudget, remaining_events: u64) -> Vec<TopicPartition> {
        budget.handed_out(&HashMap::from([(p0(), handed_out(remaining_events))]))
    }

    #[rstest::rstest]
    #[case::above_the_watermark(9, false)]
    #[case::at_the_watermark(8, false)]
    #[case::under_the_watermark(7, true)]
    fn a_hand_out_resumes_a_paused_partition_under_the_watermark(
        #[case] remaining: u64,
        #[case] expected_resume: bool,
    ) {
        let budget = budget_of_10_events_resuming_under_8();
        budget.charged(&p0(), events(10));

        assert_eq!(
            hand_out_leaving(&budget, remaining).contains(&p0()),
            expected_resume
        );
    }

    #[test]
    fn a_hand_out_never_resumes_a_partition_that_is_not_paused() {
        let budget = budget_of_10_events_resuming_under_8();

        assert!(hand_out_leaving(&budget, 0).is_empty());
    }

    #[test]
    fn a_resumed_partition_pauses_again_at_its_limit() {
        let budget = budget_of_10_events_resuming_under_8();
        budget.charged(&p0(), events(10));
        hand_out_leaving(&budget, 0);

        assert_eq!(budget.charged(&p0(), events(10)), Some(Pause));
    }

    #[test]
    fn a_forgotten_partition_starts_unpaused() {
        let budget = budget_of_10_events_resuming_under_8();
        budget.charged(&p0(), events(10));

        budget.forget_partitions(&[p0()]);

        assert_eq!(budget.charged(&p0(), events(10)), Some(Pause));
    }

    #[derive(Debug, PartialEq)]
    struct Recorded {
        paused_partitions: f64,
        pauses: HashMap<String, u64>,
        pause_seconds: Vec<f64>,
    }

    fn recorded(snapshotter: &Snapshotter) -> Recorded {
        let mut recorded = Recorded {
            paused_partitions: f64::NAN,
            pauses: HashMap::new(),
            pause_seconds: Vec::new(),
        };
        for (key, _, _, value) in snapshotter.snapshot().into_vec() {
            match (key.key().name(), value) {
                (PAUSED_PARTITIONS, DebugValue::Gauge(value)) => {
                    recorded.paused_partitions = value.into_inner();
                }
                (PAUSE_SECONDS, DebugValue::Histogram(samples)) => {
                    recorded.pause_seconds = samples.iter().map(|s| s.into_inner()).collect();
                }
                (PAUSES, DebugValue::Counter(count)) => {
                    let partition = key
                        .key()
                        .labels()
                        .find(|label| label.key() == "partition")
                        .expect("a partition label")
                        .value()
                        .to_string();
                    recorded.pauses.insert(partition, count);
                }
                _ => {}
            }
        }
        recorded
    }

    #[test]
    fn the_metrics_follow_pauses_resumes_and_revokes() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let now = Arc::new(Mutex::new(Instant::now()));
        let clock = Arc::clone(&now);
        let budget = PartitionBudget::with_clock(
            BudgetLimits::new(NonZeroU64::new(10), None, 0.8).expect("valid limits"),
            Arc::new(move || *clock.lock().unwrap()),
        );
        let advance = |seconds: u64| *now.lock().unwrap() += Duration::from_secs(seconds);

        budget.charged(&p0(), events(10));
        budget.charged(&p1(), events(10));
        advance(10);
        budget.charged(&p0(), events(12));
        assert_eq!(
            recorded(&snapshotter),
            Recorded {
                paused_partitions: 2.0,
                pauses: HashMap::from([("0".to_string(), 1), ("1".to_string(), 1)]),
                pause_seconds: Vec::new(),
            }
        );

        advance(30);
        let resume = budget.handed_out(&HashMap::from([
            (p0(), handed_out(0)),
            (p1(), handed_out(9)),
        ]));
        assert_eq!(resume, vec![p0()]);
        let after_resume = recorded(&snapshotter);
        assert_eq!(after_resume.paused_partitions, 1.0);
        assert_eq!(
            after_resume.pause_seconds,
            vec![40.0],
            "a charge while paused keeps the pause's start"
        );

        advance(60);
        budget.forget_partitions(&[p1()]);
        let after_revoke = recorded(&snapshotter);
        assert_eq!(after_revoke.paused_partitions, 0.0);
        assert_eq!(
            after_revoke.pause_seconds,
            vec![100.0],
            "a revoke ends the pause it interrupts"
        );
    }

    fn budget_of_10_events_with_a_span_of_20() -> BudgetLimits {
        BudgetLimits::new(NonZeroU64::new(10), None, 0.8)
            .and_then(|limits| limits.with_span(NonZeroU64::new(20), None))
            .expect("valid limits")
    }

    fn outstanding(open: u64, uncommitted: u64) -> Outstanding {
        Outstanding {
            open: events(open),
            uncommitted: events(uncommitted),
        }
    }

    enum Then {
        Charged(Outstanding),
        Completed { open: u64 },
        HandedOut { remaining: u64 },
    }

    struct ResumeCase {
        limits: BudgetLimits,
        paused_at: Outstanding,
        then: Vec<Then>,
        expected_resume: bool,
    }

    #[rstest::rstest]
    #[case::a_completion_under_the_budget_watermark(ResumeCase {
        limits: budget_of_10_events_with_a_span_of_20(),
        paused_at: outstanding(10, 10),
        then: vec![Then::Completed { open: 7 }],
        expected_resume: true,
    })]
    #[case::a_completion_while_uncommitted_is_at_the_span(ResumeCase {
        limits: budget_of_10_events_with_a_span_of_20(),
        paused_at: outstanding(1, 20),
        then: vec![Then::Completed { open: 0 }],
        expected_resume: false,
    })]
    #[case::a_hand_out_under_the_span_watermark(ResumeCase {
        limits: budget_of_10_events_with_a_span_of_20(),
        paused_at: outstanding(1, 20),
        then: vec![Then::HandedOut { remaining: 15 }],
        expected_resume: true,
    })]
    #[case::a_hand_out_while_open_is_at_the_budget(ResumeCase {
        limits: budget_of_10_events_with_a_span_of_20(),
        paused_at: outstanding(10, 12),
        then: vec![Then::HandedOut { remaining: 10 }],
        expected_resume: false,
    })]
    #[case::a_completion_after_a_charge_while_paused_raised_uncommitted_to_the_span_watermark(ResumeCase {
        limits: budget_of_10_events_with_a_span_of_20(),
        paused_at: outstanding(10, 15),
        then: vec![Then::Charged(outstanding(12, 17)), Then::Completed { open: 3 }],
        expected_resume: false,
    })]
    #[case::a_hand_out_after_a_charge_while_paused_raised_open_to_the_budget_watermark(ResumeCase {
        limits: budget_of_10_events_with_a_span_of_20(),
        paused_at: outstanding(1, 20),
        then: vec![Then::Charged(outstanding(9, 28)), Then::HandedOut { remaining: 15 }],
        expected_resume: false,
    })]
    #[case::a_completion_without_a_span(ResumeCase {
        limits: BudgetLimits::new(NonZeroU64::new(10), None, 0.8).expect("valid limits"),
        paused_at: outstanding(10, 10),
        then: vec![Then::Completed { open: 0 }],
        expected_resume: false,
    })]
    fn a_paused_partition_resumes_once_both_charges_are_under_their_limits(
        #[case] case: ResumeCase,
    ) {
        let budget = PartitionBudget::new(case.limits);
        assert_eq!(budget.charged(&p0(), case.paused_at), Some(Pause));

        let mut resumed = false;
        for step in case.then {
            resumed = match step {
                Then::Charged(outstanding) => {
                    assert_eq!(
                        budget.charged(&p0(), outstanding),
                        None,
                        "a paused partition pauses once"
                    );
                    false
                }
                Then::Completed { open } => budget.completed(&p0(), events(open)).is_some(),
                Then::HandedOut { remaining } => {
                    hand_out_leaving(&budget, remaining).contains(&p0())
                }
            };
        }
        assert_eq!(resumed, case.expected_resume);
    }

    fn pause_counts(snapshotter: &Snapshotter) -> HashMap<(String, String), u64> {
        let mut counts = HashMap::new();
        for (key, _, _, value) in snapshotter.snapshot().into_vec() {
            let DebugValue::Counter(count) = value else {
                continue;
            };
            let partition = key
                .key()
                .labels()
                .find(|label| label.key() == "partition")
                .map(|label| label.value().to_string());
            if let Some(partition) = partition {
                counts.insert((key.key().name().to_string(), partition), count);
            }
        }
        counts
    }

    #[test]
    fn with_a_span_a_pause_counts_under_its_limit_and_a_completion_ends_it() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let now = Arc::new(Mutex::new(Instant::now()));
        let clock = Arc::clone(&now);
        let budget = PartitionBudget::with_clock(
            budget_of_10_events_with_a_span_of_20(),
            Arc::new(move || *clock.lock().unwrap()),
        );

        budget.charged(&p0(), outstanding(10, 10));
        budget.charged(&p1(), outstanding(1, 20));
        assert_eq!(
            pause_counts(&snapshotter),
            HashMap::from([
                ((PAUSES.to_string(), "0".to_string()), 1),
                ((SPAN_PAUSES.to_string(), "1".to_string()), 1),
            ])
        );

        *now.lock().unwrap() += Duration::from_secs(5);
        budget.completed(&p0(), events(0));
        let after_resume = recorded(&snapshotter);
        assert_eq!(after_resume.paused_partitions, 1.0);
        assert_eq!(after_resume.pause_seconds, vec![5.0]);
    }

    #[test]
    fn a_budget_pause_the_span_holds_once_open_charge_drops_counts_once_as_a_span_pause() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let budget = PartitionBudget::new(budget_of_10_events_with_a_span_of_20());
        let counted = |span_pauses: u64| {
            let mut counts = HashMap::from([((PAUSES.to_string(), "0".to_string()), 1)]);
            if span_pauses > 0 {
                counts.insert((SPAN_PAUSES.to_string(), "0".to_string()), span_pauses);
            }
            counts
        };
        budget.charged(&p0(), outstanding(10, 18));

        budget.completed(&p0(), events(9));
        assert_eq!(
            pause_counts(&snapshotter),
            counted(0),
            "open charge above the budget watermark still holds it"
        );

        assert_eq!(budget.completed(&p0(), events(1)), None);
        budget.completed(&p0(), events(0));
        assert_eq!(pause_counts(&snapshotter), counted(1));
    }
}
