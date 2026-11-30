use std::collections::{HashMap, VecDeque};
use std::sync::Arc;
use std::time::Duration;

use common_kafka_consumer::{Charge, GroupCompletion, Partition, TopicPartition};
use metrics::{counter, gauge, Gauge};
use rdkafka::message::Message;
use tokio::time::Instant;

use super::completed_polls::CompletedPolls;
use super::poll::InFlightPoll;
use super::{report_revoked, Collector, Parts, PollingStrategy, Step};
use crate::charge_limit::ChargeLimit;
use crate::settlement::{Commit, GroupSettlement, RunOutcome, Settlement};

/// Nothing waits on a submitted poll: the partition budget and the in-flight
/// limit bound admission.
pub(crate) struct ContinuousPolling {
    collector: Collector,
    settlement: Arc<GroupSettlement>,
    uncommitted: UncommittedCharges,
    /// Set with the partition span. The in-flight limit then counts the open
    /// charge, so finished work held behind an unfinished offset does not stop
    /// reading, and the in-flight span bounds the uncommitted charge, which a
    /// restart replays.
    span: Option<InFlightSpan>,
    commit_progress: CommitProgress,
    completed_polls: CompletedPolls,
    limits: ChargeLimit,
    at_limit: bool,
    accepting_new_batches: bool,
    commit_due: bool,
}

impl ContinuousPolling {
    pub(crate) fn new(parts: Parts, limits: ChargeLimit) -> Self {
        Self {
            collector: Collector::new(parts.limits),
            span: None,
            settlement: parts.settlement,
            uncommitted: UncommittedCharges::default(),
            commit_progress: CommitProgress::new(parts.group_id),
            completed_polls: CompletedPolls::new(parts.debug_recorder),
            limits,
            at_limit: false,
            accepting_new_batches: true,
            commit_due: false,
        }
    }

    pub(crate) fn with_in_flight_span(mut self, limit: Option<ChargeLimit>) -> Self {
        self.span = limit.map(InFlightSpan::new);
        self
    }
}

impl PollingStrategy for ContinuousPolling {
    /// The poll in progress is not counted, so the counted charge can pass
    /// the limit by one poll.
    fn reading(&mut self) -> bool {
        let uncommitted = self.uncommitted.total();
        let in_flight = self
            .span
            .as_ref()
            .map_or(uncommitted, |span| span.open.total());
        let at_limit = self.limits.reached(in_flight);
        if at_limit && !self.at_limit {
            counter!("ingestion_consumer_in_flight_limit_reached_total").increment(1);
        }
        self.at_limit = at_limit;
        let at_span = self
            .span
            .as_mut()
            .is_some_and(|span| span.reached(uncommitted));
        self.accepting_new_batches && !at_limit && !at_span
    }

    fn deadline(&self) -> Option<Instant> {
        self.collector.deadline()
    }

    fn on_received<M: Message>(&mut self, message: &M, now: Instant) {
        self.collector.add(message, now);
    }

    fn on_completed(
        &mut self,
        completion: &GroupCompletion,
    ) -> anyhow::Result<Option<TopicPartition>> {
        if (completion.accepted as usize) < completion.offsets.len() {
            anyhow::bail!(
                "accepted {}/{} messages — not committing offsets",
                completion.accepted,
                completion.offsets.len()
            );
        }
        let Some(topic_partition) = self.uncommitted.topic_partition(completion.partition) else {
            return Ok(None);
        };
        let outcome = self.settlement.settle_run(
            topic_partition,
            completion.generation,
            &completion.offsets,
        )?;
        let RunOutcome::Settled { resume, open } = outcome else {
            return Ok(None);
        };
        if let Some(span) = &mut self.span {
            span.open.set(completion.partition, open);
        }
        self.completed_polls
            .record_settled(topic_partition, &completion.offsets);
        counter!("ingestion_consumer_messages_processed_total")
            .increment(completion.offsets.len() as u64);
        self.commit_due = true;
        Ok(resume.map(|_| topic_partition.clone()))
    }

    fn on_ticked(&mut self) {
        self.commit_due = true;
    }

    fn on_assigned(&mut self, topic_partitions: &[TopicPartition]) {
        self.forget_partitions(topic_partitions);
    }

    fn on_drain_started(&mut self, topic_partitions: &[TopicPartition]) {
        report_revoked(self.collector.remove_partitions(topic_partitions) as u64);
    }

    fn on_drain_finished(&mut self, topic_partitions: &[TopicPartition]) -> Option<Commit> {
        let commit = self
            .settlement
            .take_all()
            .map(|commit| self.record_commit(commit));
        self.on_revoked(topic_partitions);
        commit
    }

    fn on_revoked(&mut self, topic_partitions: &[TopicPartition]) {
        self.forget_partitions(topic_partitions);
    }

    fn on_shutdown(&mut self) {
        self.accepting_new_batches = false;
        self.commit_due = true;
        self.collector.discard();
    }

    fn on_submitted(&mut self, poll: InFlightPoll) {
        if let Some(span) = &mut self.span {
            for topic_partition in poll.uncommitted.keys() {
                span.open.set(
                    Partition(topic_partition.partition),
                    self.settlement.open(topic_partition),
                );
            }
        }
        self.uncommitted.record_poll(&poll);
        self.commit_progress.record_poll(&poll);
        self.completed_polls.record_poll(&poll);
    }

    fn next_step(&mut self, now: Instant) -> Option<Step> {
        if std::mem::take(&mut self.commit_due) {
            let commit = if self.accepting_new_batches {
                self.settlement.take_due(now.into_std())
            } else {
                self.settlement.take_all()
            };
            let commit = commit.map(|commit| self.record_commit(commit));
            self.commit_progress.report_age(now.into_std());
            if let Some(commit) = commit {
                return Some(Step::Commit(commit));
            }
        }
        if let Some(collected) = self.collector.take_ready(now) {
            return Some(Step::Submit(collected));
        }
        (!self.accepting_new_batches && self.uncommitted.is_empty()).then_some(Step::Stop)
    }
}

impl ContinuousPolling {
    fn record_commit(&mut self, commit: Commit) -> Commit {
        self.uncommitted.record_commit(&commit);
        self.commit_progress.record_commit(&commit);
        commit
    }

    fn forget_partitions(&mut self, topic_partitions: &[TopicPartition]) {
        let building = self.collector.remove_partitions(topic_partitions) as u64;
        self.uncommitted.forget(topic_partitions);
        if let Some(span) = &mut self.span {
            span.open.forget(topic_partitions);
        }
        self.commit_progress.forget(topic_partitions);
        self.completed_polls.forget(topic_partitions);
        report_revoked(building);
    }
}

const COMMIT_AGE: &str = "ingestion_consumer_partition_commit_age_seconds";
const COMMIT_AGE_MAX: &str = "ingestion_consumer_partition_commit_age_max_seconds";

/// Each partition's submitted poll slices that no commit has passed yet.
struct CommitProgress {
    group_id: Arc<str>,
    partitions: HashMap<TopicPartition, PartitionSlices>,
    commit_age_max: Gauge,
}

struct PartitionSlices {
    topic: Arc<str>,
    partition: Arc<str>,
    slices: VecDeque<SubmittedSlice>,
    commit_age: Gauge,
}

impl PartitionSlices {
    fn new(topic_partition: &TopicPartition) -> Self {
        let topic: Arc<str> = Arc::from(topic_partition.topic.as_str());
        let partition: Arc<str> = Arc::from(topic_partition.partition.to_string());
        Self {
            commit_age: gauge!(COMMIT_AGE, "topic" => topic.clone(), "partition" => partition.clone()),
            topic,
            partition,
            slices: VecDeque::new(),
        }
    }
}

struct SubmittedSlice {
    last_offset: i64,
    latest_kafka_ts: i64,
    submitted_at: std::time::Instant,
}

impl CommitProgress {
    fn new(group_id: String) -> Self {
        Self {
            group_id: Arc::from(group_id),
            partitions: HashMap::new(),
            commit_age_max: gauge!(COMMIT_AGE_MAX),
        }
    }

    fn record_poll(&mut self, poll: &InFlightPoll) {
        // A partition whose charge the ledger rejected never commits this
        // slice, so recording it would grow its commit age forever.
        for (topic_partition, deliveries) in poll.charged_partitions() {
            self.partitions
                .entry(topic_partition.clone())
                .or_insert_with(|| PartitionSlices::new(topic_partition))
                .slices
                .push_back(SubmittedSlice {
                    last_offset: deliveries.span.last,
                    latest_kafka_ts: deliveries.latest_kafka_ts,
                    submitted_at: poll.dispatched_at,
                });
        }
    }

    fn report_age(&self, now: std::time::Instant) {
        let mut max = Duration::ZERO;
        for partition in self.partitions.values() {
            let age = partition.slices.front().map_or(Duration::ZERO, |slice| {
                now.saturating_duration_since(slice.submitted_at)
            });
            partition.commit_age.set(age.as_secs_f64());
            max = max.max(age);
        }
        self.commit_age_max.set(max.as_secs_f64());
    }

    fn record_commit(&mut self, commit: &Commit) {
        for (topic_partition, next_to_read) in &commit.offsets {
            let Some(partition) = self.partitions.get_mut(topic_partition) else {
                continue;
            };
            let polls = &mut partition.slices;
            let mut latest = None;
            while polls
                .front()
                .is_some_and(|slice| slice.last_offset < next_to_read.0)
            {
                let slice = polls.pop_front().expect("checked above");
                latest = latest.max(Some(slice.latest_kafka_ts));
            }
            if let Some(latest) = latest {
                // Same name as the Node.js consumer's gauge, so one dashboard reads both.
                gauge!(
                    "latest_processed_timestamp_ms",
                    "topic" => partition.topic.clone(),
                    "partition" => partition.partition.clone(),
                    "groupId" => self.group_id.clone()
                )
                .set(latest as f64);
            }
        }
    }

    /// The `metrics` crate cannot delete a series, so a partition this pod no
    /// longer owns reports an age of 0.
    fn forget(&mut self, topic_partitions: &[TopicPartition]) {
        for topic_partition in topic_partitions {
            if let Some(partition) = self.partitions.remove(topic_partition) {
                partition.commit_age.set(0.0);
            }
        }
    }
}

/// Keyed by partition number, because a completion carries no topic.
#[derive(Default)]
struct UncommittedCharges {
    partitions: HashMap<Partition, (TopicPartition, Charge)>,
    total: Charge,
}

impl UncommittedCharges {
    fn total(&self) -> Charge {
        self.total
    }

    fn is_empty(&self) -> bool {
        self.total == Charge::ZERO
    }

    /// `None` once the partition is forgotten, until its next charge.
    fn topic_partition(&self, partition: Partition) -> Option<&TopicPartition> {
        self.partitions
            .get(&partition)
            .map(|(topic_partition, _)| topic_partition)
    }

    fn record_poll(&mut self, poll: &InFlightPoll) {
        for (topic_partition, &charge) in &poll.uncommitted {
            let previous = self.partitions.insert(
                Partition(topic_partition.partition),
                (topic_partition.clone(), charge),
            );
            self.replace(previous.map(|(_, charge)| charge), charge);
        }
    }

    fn record_commit(&mut self, commit: &Commit) {
        for (topic_partition, &charge) in &commit.uncommitted {
            if let Some((_, partition)) = self
                .partitions
                .get_mut(&Partition(topic_partition.partition))
            {
                let previous = std::mem::replace(partition, charge);
                self.replace(Some(previous), charge);
            }
        }
    }

    fn forget(&mut self, topic_partitions: &[TopicPartition]) {
        for topic_partition in topic_partitions {
            let previous = self
                .partitions
                .remove(&Partition(topic_partition.partition));
            self.replace(previous.map(|(_, charge)| charge), Charge::ZERO);
        }
    }

    fn replace(&mut self, previous: Option<Charge>, charge: Charge) {
        self.total = self.total - previous.unwrap_or(Charge::ZERO) + charge;
    }
}

const IN_FLIGHT_SPAN_REACHED: &str = "ingestion_consumer_in_flight_span_reached_total";

struct InFlightSpan {
    limit: ChargeLimit,
    open: OpenCharges,
    reached: bool,
}

impl InFlightSpan {
    fn new(limit: ChargeLimit) -> Self {
        Self {
            limit,
            open: OpenCharges::default(),
            reached: false,
        }
    }

    fn reached(&mut self, uncommitted: Charge) -> bool {
        let reached = self.limit.reached(uncommitted);
        if reached && !self.reached {
            counter!(IN_FLIGHT_SPAN_REACHED).increment(1);
        }
        self.reached = reached;
        reached
    }
}

#[derive(Default)]
struct OpenCharges {
    partitions: HashMap<Partition, Charge>,
    total: Charge,
}

impl OpenCharges {
    fn total(&self) -> Charge {
        self.total
    }

    fn set(&mut self, partition: Partition, open: Charge) {
        let previous = self.partitions.insert(partition, open);
        self.total = self.total - previous.unwrap_or(Charge::ZERO) + open;
    }

    fn forget(&mut self, topic_partitions: &[TopicPartition]) {
        for topic_partition in topic_partitions {
            if let Some(previous) = self
                .partitions
                .remove(&Partition(topic_partition.partition))
            {
                self.total -= previous;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;
    use std::num::NonZeroU64;

    use common_kafka_consumer::Offset;
    use metrics_util::debugging::{DebugValue, DebuggingRecorder, Snapshotter};

    use super::super::harness::{completion, p, Harness};
    use super::*;
    use crate::partition_budget::BudgetLimits;

    fn continuous(in_flight_events: u64) -> Harness<ContinuousPolling> {
        Harness::new(|parts| {
            ContinuousPolling::new(
                parts,
                ChargeLimit::new(NonZeroU64::new(in_flight_events), None),
            )
        })
    }

    #[test]
    fn the_continuous_strategy_stops_reading_one_poll_past_its_limit_until_a_commit() {
        let mut harness = continuous(1);

        harness.receive(0, &[0, 1]);
        assert!(
            harness.poller.reading(),
            "the poll in progress is not counted"
        );
        harness.after_the_batch_timeout();
        assert_eq!(harness.submit(), HashMap::from([(p(0), (0, 1))]));
        assert!(!harness.poller.reading());

        harness.complete(0, &[0, 1]);
        assert!(
            !harness.poller.reading(),
            "a completion frees no room before its commit"
        );
        assert_eq!(harness.commit(), HashMap::from([(p(0), Offset(2))]));
        assert!(harness.poller.reading());
    }

    fn continuous_with_a_span(
        in_flight_events: u64,
        budget_events: u64,
        span_events: u64,
        in_flight_span_events: u64,
    ) -> Harness<ContinuousPolling> {
        let budget = BudgetLimits::new(NonZeroU64::new(budget_events), None, 0.8)
            .and_then(|budget| budget.with_span(NonZeroU64::new(span_events), None))
            .expect("valid limits");
        Harness::with_budget(budget, |parts| {
            ContinuousPolling::new(
                parts,
                ChargeLimit::new(NonZeroU64::new(in_flight_events), None),
            )
            .with_in_flight_span(Some(ChargeLimit::new(
                NonZeroU64::new(in_flight_span_events),
                None,
            )))
        })
    }

    enum RoomFreedBy {
        ACompletionBehindTheFrontier,
        ARevoke,
    }

    #[rstest::rstest]
    #[case::a_completion_behind_the_frontier(RoomFreedBy::ACompletionBehindTheFrontier)]
    #[case::a_revoke(RoomFreedBy::ARevoke)]
    fn with_a_span_the_in_flight_limit_counts_open_charge(#[case] freed_by: RoomFreedBy) {
        let mut harness = continuous_with_a_span(3, 1_000, 10_000, 100_000);
        harness.receive(0, &[0, 1, 2, 3]);
        harness.after_the_batch_timeout();
        harness.submit();
        assert!(!harness.poller.reading());
        harness.complete(0, &[3]);
        assert!(
            !harness.poller.reading(),
            "the open charge is still at the limit"
        );

        match freed_by {
            RoomFreedBy::ACompletionBehindTheFrontier => harness.complete(0, &[1, 2]),
            RoomFreedBy::ARevoke => harness.revoke(0),
        }
        assert!(harness.poller.reading());
        assert!(harness.step().is_none(), "no commit freed the room");
    }

    #[test]
    fn with_a_span_finished_work_holds_the_in_flight_span_until_its_commit() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let span_reached = || {
            snapshotter
                .snapshot()
                .into_vec()
                .into_iter()
                .find_map(|(key, _, _, value)| match value {
                    DebugValue::Counter(count) if key.key().name() == IN_FLIGHT_SPAN_REACHED => {
                        Some(count)
                    }
                    _ => None,
                })
                .unwrap_or_default()
        };
        let mut harness = continuous_with_a_span(1_000, 1_000, 10_000, 4);
        harness.receive(0, &[0, 1, 2, 3]);
        harness.after_the_batch_timeout();
        harness.submit();

        harness.complete(0, &[1, 2, 3]);
        assert!(
            !harness.poller.reading(),
            "finished work behind offset 0 still counts toward the in-flight span"
        );
        harness.complete(0, &[0]);
        assert!(
            !harness.poller.reading(),
            "a completion frees no room before its commit"
        );
        assert_eq!(harness.commit(), HashMap::from([(p(0), Offset(4))]));
        assert!(harness.poller.reading());
        assert_eq!(span_reached(), 1);
    }

    #[rstest::rstest]
    #[case::open_charge_under_the_watermark(&[1, 2], Some(p(0)))]
    #[case::open_charge_at_the_watermark(&[2], None)]
    fn a_completion_behind_an_unfinished_offset_resumes_a_partition_paused_on_open_charge(
        #[case] completed: &[i64],
        #[case] expected_resume: Option<TopicPartition>,
    ) {
        let mut harness = continuous_with_a_span(1_000, 3, 100, 100_000);
        harness.receive(0, &[0, 1, 2]);
        harness.after_the_batch_timeout();
        harness.submit();

        let resume = harness
            .poller
            .on_completed(&completion(harness.ledger.generation(&p(0)), 0, completed))
            .expect("the completion applies");

        assert_eq!(resume, expected_resume);
        assert!(
            harness.step().is_none(),
            "offset 0 holds the commit, so only a completion can resume"
        );
    }

    #[test]
    fn a_revoke_removes_the_partitions_messages_received_before_it() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[10, 11]);
        harness.receive(1, &[20]);

        harness.poller.on_revoked(&[p(0)]);
        harness.receive(0, &[11]);
        harness.after_the_batch_timeout();

        assert_eq!(
            harness.submit(),
            HashMap::from([(p(0), (11, 11)), (p(1), (20, 20))]),
            "the redelivery after the revoke stays"
        );
    }

    #[test]
    fn a_revoke_after_the_partitions_poll_was_submitted_admits_its_last_offset_again() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[10]);
        harness.after_the_batch_timeout();
        harness.submit();

        harness.revoke(0);
        harness.receive(0, &[10]);
        harness.after_the_batch_timeout();

        assert_eq!(harness.submit(), HashMap::from([(p(0), (10, 10))]));
    }

    #[test]
    fn a_message_delivered_twice_is_charged_and_committed_once() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[0, 1, 1, 2]);
        harness.after_the_batch_timeout();
        assert_eq!(harness.submit(), HashMap::from([(p(0), (0, 2))]));
        harness.receive(0, &[2, 3]);
        harness.after_the_batch_timeout();
        assert_eq!(harness.submit(), HashMap::from([(p(0), (3, 3))]));

        harness.complete(0, &[0, 1, 2]);
        harness.complete(0, &[3]);
        assert_eq!(harness.commit(), HashMap::from([(p(0), Offset(4))]));
    }

    #[test]
    fn a_completion_from_before_a_revoke_settles_nothing_in_the_next_assignment() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let processed = || {
            snapshotter
                .snapshot()
                .into_vec()
                .into_iter()
                .find_map(|(key, _, _, value)| match value {
                    DebugValue::Counter(count)
                        if key.key().name() == "ingestion_consumer_messages_processed_total" =>
                    {
                        Some(count)
                    }
                    _ => None,
                })
                .unwrap_or_default()
        };
        let mut harness = continuous(1_000);
        harness.receive(0, &[0, 1]);
        harness.after_the_batch_timeout();
        harness.submit();
        let before = harness.ledger.generation(&p(0));

        harness.revoke(0);
        harness.receive(0, &[0, 1]);
        harness.after_the_batch_timeout();
        harness.submit();

        harness.complete_under(before, 0, &[0, 1]);
        harness.poller.on_ticked();
        assert!(
            harness.step().is_none(),
            "the old assignment's completion is stale"
        );
        assert_eq!(processed(), 0, "a stale completion processed nothing");
        assert_eq!(
            harness.completed_polls(),
            polls(&[]),
            "a stale completion completes no poll of the next assignment"
        );
        harness.complete(0, &[0, 1]);
        assert_eq!(harness.commit(), HashMap::from([(p(0), Offset(2))]));
        assert_eq!(processed(), 2);
        assert_eq!(harness.completed_polls(), polls(&[("poll-1", 2)]));
    }

    #[test]
    fn a_started_drain_drops_the_poll_in_progress_and_settles_what_was_submitted() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[0, 1]);
        harness.after_the_batch_timeout();
        harness.submit();
        harness.receive(0, &[2]);

        harness.poller.on_drain_started(&[p(0)]);
        harness.after_the_batch_timeout();
        assert!(
            harness.step().is_none(),
            "offset 2 was never charged, so the new owner reads it"
        );

        harness.complete(0, &[0, 1]);
        assert_eq!(harness.commit(), HashMap::from([(p(0), Offset(2))]));
    }

    #[test]
    fn a_finished_drain_commits_up_to_the_first_unprocessed_offset() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[0, 1, 2]);
        harness.after_the_batch_timeout();
        harness.submit();

        harness.poller.on_drain_started(&[p(0)]);
        harness.complete(0, &[0, 2]);

        assert_eq!(
            harness.finish_drain(0),
            HashMap::from([(p(0), Offset(1))]),
            "offset 1 came back unfinished"
        );
    }

    #[test]
    fn a_finished_drain_frees_the_partitions_charge_and_ignores_its_late_completions() {
        let mut harness = continuous(3);
        harness.receive(0, &[0, 1, 2]);
        harness.after_the_batch_timeout();
        harness.submit();
        assert!(!harness.poller.reading());
        let drained_generation = harness.ledger.generation(&p(0));

        harness.poller.on_drain_started(&[p(0)]);
        assert_eq!(harness.finish_drain(0), HashMap::new());
        assert!(
            harness.poller.reading(),
            "a drained partition holds no charge"
        );

        harness.complete_under(drained_generation, 0, &[0, 1, 2]);
        harness.poller.on_ticked();
        assert!(
            harness.step().is_none(),
            "a late completion commits nothing"
        );
    }

    #[test]
    fn a_revoke_frees_the_partitions_charge() {
        let mut harness = continuous(3);
        harness.receive(0, &[0, 1, 2]);
        harness.after_the_batch_timeout();
        harness.submit();
        assert!(!harness.poller.reading());

        harness.revoke(0);
        assert!(
            harness.poller.reading(),
            "a revoked partition holds no charge"
        );

        harness.receive(0, &[0, 1, 2]);
        harness.after_the_batch_timeout();
        harness.submit();
        assert!(
            !harness.poller.reading(),
            "the new assignment's charge counts in full"
        );
    }

    #[test]
    fn the_limit_sums_each_partitions_uncommitted_charge() {
        let mut harness = continuous(5);
        harness.receive(0, &[0, 1]);
        harness.after_the_batch_timeout();
        harness.submit();
        harness.receive(0, &[2, 3]);
        harness.after_the_batch_timeout();
        harness.submit();
        assert!(
            harness.poller.reading(),
            "a second submit replaces the partition's charge"
        );

        harness.receive(1, &[0]);
        harness.after_the_batch_timeout();
        harness.submit();
        assert!(
            !harness.poller.reading(),
            "the partitions' charges add up to the limit"
        );

        harness.complete(0, &[0, 1]);
        assert_eq!(harness.commit(), HashMap::from([(p(0), Offset(2))]));
        assert!(
            harness.poller.reading(),
            "a commit frees only the offsets it passed"
        );
    }

    #[test]
    fn a_completion_a_worker_did_not_accept_in_full_fails() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[0, 1]);
        harness.after_the_batch_timeout();
        harness.submit();
        let mut short = completion(harness.ledger.generation(&p(0)), 0, &[0, 1]);
        short.accepted = 1;

        let error = harness
            .poller
            .on_completed(&short)
            .expect_err("a dropped message must not commit");
        assert!(error.to_string().contains("accepted 1/2"), "{error}");
    }

    #[test]
    fn a_commit_reports_the_newest_kafka_timestamp_it_passed() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let latest_processed = || {
            snapshotter
                .snapshot()
                .into_vec()
                .into_iter()
                .find_map(|(key, _, _, value)| match value {
                    DebugValue::Gauge(ts)
                        if key.key().name() == "latest_processed_timestamp_ms" =>
                    {
                        Some(ts.into_inner())
                    }
                    _ => None,
                })
        };
        let mut harness = continuous(1_000);
        harness.receive(0, &[0, 1]);
        harness.after_the_batch_timeout();
        harness.submit();
        assert_eq!(latest_processed(), None);

        harness.complete(0, &[0, 1]);
        harness.commit();

        assert_eq!(latest_processed(), Some(1_000.0));
    }

    /// Partition 0's commit age and the pod's maximum, keyed "0" and "max".
    fn commit_ages(snapshotter: &Snapshotter) -> HashMap<String, f64> {
        let mut ages = HashMap::new();
        for (key, _, _, value) in snapshotter.snapshot().into_vec() {
            let DebugValue::Gauge(age) = value else {
                continue;
            };
            let series = match key.key().name() {
                COMMIT_AGE => key
                    .key()
                    .labels()
                    .find(|label| label.key() == "partition")
                    .expect("a partition label")
                    .value()
                    .to_string(),
                COMMIT_AGE_MAX => "max".to_string(),
                _ => continue,
            };
            ages.insert(series, age.into_inner());
        }
        ages
    }

    fn partition_0_age(seconds: f64) -> HashMap<String, f64> {
        HashMap::from([("0".to_string(), seconds), ("max".to_string(), seconds)])
    }

    enum HeldUntil {
        TheOldestPollCommits,
        ThePartitionIsRevoked,
    }

    #[rstest::rstest]
    #[case::the_oldest_poll_commits(HeldUntil::TheOldestPollCommits)]
    #[case::the_partition_is_revoked(HeldUntil::ThePartitionIsRevoked)]
    fn a_partition_reports_the_commit_age_of_its_oldest_poll(#[case] held_until: HeldUntil) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let mut harness = continuous(1_000);
        harness.receive(0, &[0]);
        harness.receive(1, &[0]);
        harness.after_the_batch_timeout();
        harness.submit_with_a_stale_charge_on(&[1]);
        let oldest = harness.now;
        harness.now += Duration::from_secs(10);
        harness.receive(0, &[1]);
        harness.after_the_batch_timeout();
        harness.submit();
        let newer = harness.now;

        harness.now += Duration::from_secs(20);
        harness.poller.on_ticked();
        harness.step();
        assert_eq!(
            commit_ages(&snapshotter),
            partition_0_age((harness.now - oldest).as_secs_f64()),
            "a tick reports the oldest poll while nothing commits, and the rejected partition 1 has no age"
        );

        harness.now += Duration::from_secs(30);
        let expected = match held_until {
            HeldUntil::TheOldestPollCommits => {
                harness.complete(0, &[0]);
                harness.commit();
                partition_0_age((harness.now - newer).as_secs_f64())
            }
            HeldUntil::ThePartitionIsRevoked => {
                harness.revoke(0);
                harness.poller.on_ticked();
                harness.step();
                partition_0_age(0.0)
            }
        };
        assert_eq!(commit_ages(&snapshotter), expected);
    }

    #[test]
    fn shutdown_drops_the_poll_in_progress_and_stops_once_in_flight_work_drains() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[0]);
        harness.after_the_batch_timeout();
        harness.submit();
        harness.receive(0, &[1]);

        harness.poller.on_shutdown();
        assert!(!harness.poller.reading());
        assert_eq!(harness.poller.deadline(), None);
        assert!(harness.step().is_none(), "offset 0 is still in flight");

        harness.complete(0, &[0]);
        assert_eq!(harness.commit(), HashMap::from([(p(0), Offset(1))]));
        assert!(matches!(harness.step(), Some(Step::Stop)));
    }

    fn polls(completed: &[(&str, u32)]) -> Vec<(String, u32)> {
        completed
            .iter()
            .map(|&(poll_id, accepted)| (poll_id.to_string(), accepted))
            .collect()
    }

    #[test]
    fn a_poll_completes_once_its_own_offsets_settle_on_every_partition() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[0, 2]);
        harness.receive(1, &[0]);
        harness.after_the_batch_timeout();
        harness.submit();
        harness.receive(0, &[4, 5]);
        harness.after_the_batch_timeout();
        harness.submit();

        harness.complete(0, &[2, 4, 5]);
        assert_eq!(
            harness.completed_polls(),
            polls(&[("poll-1", 2)]),
            "a later poll completes before an earlier one"
        );

        harness.complete(0, &[0]);
        assert_eq!(
            harness.completed_polls(),
            polls(&[("poll-1", 2)]),
            "partition 1 still holds poll-0"
        );

        harness.complete(1, &[0]);
        assert_eq!(
            harness.completed_polls(),
            polls(&[("poll-1", 2), ("poll-0", 3)]),
            "a compacted offset inside a poll's span never settles, so it does not count"
        );
    }

    #[test]
    fn a_poll_completes_without_a_partition_whose_charge_the_ledger_rejected() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[0]);
        harness.receive(1, &[0]);
        harness.after_the_batch_timeout();
        harness.submit_with_a_stale_charge_on(&[1]);

        harness.complete(0, &[0]);

        assert_eq!(harness.completed_polls(), polls(&[("poll-0", 1)]));
    }

    #[test]
    fn a_revoke_leaves_a_poll_its_other_partitions_and_drops_a_poll_it_empties() {
        let mut harness = continuous(1_000);
        harness.receive(0, &[0, 1]);
        harness.receive(1, &[0]);
        harness.after_the_batch_timeout();
        harness.submit();
        harness.receive(0, &[2]);
        harness.after_the_batch_timeout();
        harness.submit();

        harness.revoke(0);
        harness.receive(0, &[0]);
        harness.after_the_batch_timeout();
        harness.submit();
        harness.complete(1, &[0]);
        harness.complete(0, &[0]);

        assert_eq!(
            harness.completed_polls(),
            polls(&[("poll-0", 1), ("poll-2", 1)]),
            "poll-1 held only the revoked partition"
        );
    }
}
