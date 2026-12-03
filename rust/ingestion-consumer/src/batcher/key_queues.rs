//! Per-key message queues that keep per-key order: a key has at most one run
//! out, and its later messages wait until that run settles.

use std::cell::Cell;
use std::cmp::Ordering;
use std::collections::{BTreeSet, HashMap, HashSet, VecDeque};
use std::num::NonZeroUsize;
use std::sync::Arc;
use std::time::{Duration, Instant};

use common_kafka_consumer::{Offset, Partition};

use super::governor::Direction;
use super::request::RequestClass;
use crate::types::{Group, SerializedKafkaMessage};

#[derive(Clone, Debug)]
pub struct KeyRun {
    pub routing_key: Arc<str>,
    pub messages: Vec<SerializedKafkaMessage>,
}

impl KeyRun {
    /// An unkeyed group gets a synthetic key: it has no per-key order to keep.
    /// Each message takes its partition's generation from `generations`.
    pub fn from_groups(groups: Vec<Group>, generations: &HashMap<Partition, u64>) -> Vec<KeyRun> {
        let mut runs: Vec<KeyRun> = Vec::with_capacity(groups.len());
        let mut index_by_key: HashMap<Arc<str>, usize> = HashMap::new();
        for group in groups {
            let routing_key: Arc<str> = match group.key {
                Some(key) => key.into(),
                None => {
                    let first = group.messages.first().map_or(Offset(-1), |m| m.offset);
                    format!(":{}:{}", group.partition, first).into()
                }
            };
            let generation = generations.get(&group.partition).copied().unwrap_or(0);
            let messages = group.messages.into_iter().map(|m| SerializedKafkaMessage {
                generation,
                ..m.message
            });
            match index_by_key.get(&routing_key) {
                Some(&index) => runs[index].messages.extend(messages),
                None => {
                    index_by_key.insert(routing_key.clone(), runs.len());
                    runs.push(KeyRun {
                        routing_key,
                        messages: messages.collect(),
                    });
                }
            }
        }
        runs
    }
}

pub(super) fn payload_bytes(messages: &[SerializedKafkaMessage]) -> usize {
    messages
        .iter()
        .map(SerializedKafkaMessage::payload_bytes)
        .sum()
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ReadySize {
    pub messages: usize,
    pub bytes: usize,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct RunCap {
    pub messages: Option<NonZeroUsize>,
    pub bytes: Option<NonZeroUsize>,
}

impl RunCap {
    pub fn reached(&self, size: ReadySize) -> bool {
        self.messages.is_some_and(|cap| size.messages >= cap.get())
            || self.bytes.is_some_and(|cap| size.bytes >= cap.get())
    }
}

impl std::ops::AddAssign for ReadySize {
    fn add_assign(&mut self, other: Self) {
        self.messages += other.messages;
        self.bytes += other.bytes;
    }
}

pub struct ReadyRun {
    pub class: RequestClass,
    pub run: KeyRun,
    pub bytes: usize,
    pub first_arrival: Instant,
}

impl ReadyRun {
    fn size(&self) -> ReadySize {
        ReadySize {
            messages: self.run.messages.len(),
            bytes: self.bytes,
        }
    }
}

/// Every settle releases a claim the queues handed out, so this is a
/// bookkeeping bug.
#[derive(Debug, thiserror::Error, PartialEq, Eq)]
#[error("settled key {routing_key} without a claim")]
pub struct UnclaimedSettle {
    pub routing_key: String,
}

/// The round trip of a run sent with a budget, and that budget.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Timing {
    pub elapsed: Duration,
    pub soft_budget: Duration,
}

/// A settle with a `timing` fits the key's run size to it; one without
/// leaves the size.
pub enum Settlement {
    Done {
        timing: Option<Timing>,
    },
    Unfinished {
        messages: Vec<SerializedKafkaMessage>,
        finished: usize,
        retry_at: Option<Instant>,
        timing: Option<Timing>,
    },
    Failed {
        messages: Vec<SerializedKafkaMessage>,
        retry_at: Instant,
    },
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Settled {
    pub evicted: bool,
    pub resized: Option<Direction>,
}

/// Consecutive messages of one class. A claim takes its run off the front.
struct Segment {
    class: RequestClass,
    bytes: usize,
    messages: VecDeque<SerializedKafkaMessage>,
    /// When each push or requeue arrived and how many of `messages` it
    /// brought, in the order of `messages`. A requeue at the front is newer
    /// than the entries behind it, so a run reports the earliest arrival of
    /// the entries it takes.
    arrivals: VecDeque<(Instant, usize)>,
    /// The head for the last `max` asked, because `ready_size` asks on every
    /// push and take. An append keeps it; any other change clears it.
    head: Cell<Option<(usize, ReadySize)>>,
}

impl Segment {
    fn new(class: RequestClass) -> Self {
        Self {
            class,
            bytes: 0,
            messages: VecDeque::new(),
            arrivals: VecDeque::new(),
            head: Cell::new(None),
        }
    }

    fn push(&mut self, messages: Vec<SerializedKafkaMessage>, now: Instant) {
        if messages.is_empty() {
            return;
        }
        self.arrivals.push_back((now, messages.len()));
        self.bytes += payload_bytes(&messages);
        self.messages.extend(messages);
    }

    fn push_front(&mut self, messages: Vec<SerializedKafkaMessage>, now: Instant) {
        if messages.is_empty() {
            return;
        }
        self.arrivals.push_front((now, messages.len()));
        self.bytes += payload_bytes(&messages);
        for message in messages.into_iter().rev() {
            self.messages.push_front(message);
        }
        self.head.set(None);
    }

    fn size(&self) -> ReadySize {
        ReadySize {
            messages: self.messages.len(),
            bytes: self.bytes,
        }
    }

    /// The run a claim takes: at most `max` messages from the front, which
    /// stop once their bytes reach `cap_bytes`. The message that reaches it
    /// is in the run.
    fn head(&self, max: usize, cap_bytes: Option<NonZeroUsize>) -> ReadySize {
        let max = max.min(self.messages.len());
        let last_bytes = self
            .messages
            .back()
            .map_or(0, SerializedKafkaMessage::payload_bytes);
        let whole = max == self.messages.len()
            && cap_bytes.is_none_or(|cap| self.bytes - last_bytes < cap.get());
        if whole {
            return self.size();
        }
        match self.head.get() {
            Some((cached, head)) if cached == max => {
                debug_assert_eq!(head, self.scan_head(max, cap_bytes));
                head
            }
            _ => {
                let head = self.scan_head(max, cap_bytes);
                self.head.set(Some((max, head)));
                head
            }
        }
    }

    fn scan_head(&self, max: usize, cap_bytes: Option<NonZeroUsize>) -> ReadySize {
        let mut head = ReadySize::default();
        for message in self.messages.iter().take(max) {
            head.messages += 1;
            head.bytes += message.payload_bytes();
            if cap_bytes.is_some_and(|cap| head.bytes >= cap.get()) {
                break;
            }
        }
        head
    }

    /// Removes the head that `head` reported, and returns it with the arrival
    /// of its oldest message.
    fn take_head(&mut self, head: ReadySize) -> (Vec<SerializedKafkaMessage>, Instant) {
        let messages: Vec<_> = self.messages.drain(..head.messages).collect();
        self.bytes -= head.bytes;
        let mut first_arrival = None::<Instant>;
        let mut left = head.messages;
        while left > 0 {
            let front = self
                .arrivals
                .front_mut()
                .expect("arrivals cover the messages");
            first_arrival = Some(first_arrival.map_or(front.0, |at| at.min(front.0)));
            if front.1 <= left {
                left -= front.1;
                self.arrivals.pop_front();
            } else {
                front.1 -= left;
                left = 0;
            }
        }
        self.head.set(None);
        (messages, first_arrival.expect("a run holds messages"))
    }

    fn retain(&mut self, keep: impl Fn(&SerializedKafkaMessage) -> bool) -> ReadySize {
        let before = self.messages.len();
        let mut dropped_bytes = 0;
        let mut messages = std::mem::take(&mut self.messages).into_iter();
        for (_, count) in self.arrivals.iter_mut() {
            let mut kept = 0;
            for message in messages.by_ref().take(*count) {
                if keep(&message) {
                    self.messages.push_back(message);
                    kept += 1;
                } else {
                    dropped_bytes += message.payload_bytes();
                }
            }
            *count = kept;
        }
        self.arrivals.retain(|(_, count)| *count > 0);
        self.bytes -= dropped_bytes;
        self.head.set(None);
        ReadySize {
            messages: before - self.messages.len(),
            bytes: dropped_bytes,
        }
    }
}

struct Claim {
    assignment_epoch: u64,
    /// Requeued messages of these partitions drop; the new owner replays them.
    revoked: Vec<(String, i32)>,
}

#[derive(Default)]
struct KeyState {
    segments: VecDeque<Segment>,
    claim: Option<Claim>,
    retry_at: Option<Instant>,
    /// At most this many messages go in the key's next run. `None` leaves
    /// only the run cap.
    run_size: Option<NonZeroUsize>,
}

impl KeyState {
    fn is_ready(&self) -> bool {
        self.claim.is_none() && self.retry_at.is_none() && !self.segments.is_empty()
    }

    fn is_idle(&self) -> bool {
        self.claim.is_none() && self.retry_at.is_none() && self.segments.is_empty()
    }

    fn max_run(&self, cap: RunCap) -> usize {
        let size = self.run_size.map_or(usize::MAX, NonZeroUsize::get);
        let cap = cap.messages.map_or(usize::MAX, NonZeroUsize::get);
        size.min(cap)
    }

    fn ready_size(&self, cap: RunCap) -> Option<(RequestClass, ReadySize)> {
        if !self.is_ready() {
            return None;
        }
        let front = self.segments.front()?;
        Some((front.class, front.head(self.max_run(cap), cap.bytes)))
    }

    fn append(&mut self, class: RequestClass, messages: Vec<SerializedKafkaMessage>, now: Instant) {
        if !self.segments.back().is_some_and(|back| back.class == class) {
            self.segments.push_back(Segment::new(class));
        }
        let back = self
            .segments
            .back_mut()
            .expect("a back segment of the class");
        back.push(messages, now);
    }

    fn claim_front(&mut self, routing_key: Arc<str>, cap: RunCap) -> ReadyRun {
        let max = self.max_run(cap);
        let front = self.segments.front_mut().expect("a ready key has messages");
        let class = front.class;
        let head = front.head(max, cap.bytes);
        let (messages, first_arrival) = front.take_head(head);
        if front.messages.is_empty() {
            self.segments.pop_front();
        }
        self.claim = Some(Claim {
            assignment_epoch: class.assignment_epoch,
            revoked: Vec::new(),
        });
        ReadyRun {
            class,
            bytes: head.bytes,
            first_arrival,
            run: KeyRun {
                routing_key,
                messages,
            },
        }
    }
}

/// Per class, the sum of every ready key's `ready_size`, in send order:
/// replays first, then by assignment epoch. Older work holds back commits
/// and polling, so it goes ahead of newer work.
#[derive(Default)]
struct ReadySizes(Vec<(RequestClass, ReadySize)>);

impl ReadySizes {
    fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    fn as_slice(&self) -> &[(RequestClass, ReadySize)] {
        &self.0
    }

    /// Replaces one key's share: `before` is its `ready_size` before a
    /// change, `after` the one after.
    fn replace(
        &mut self,
        before: Option<(RequestClass, ReadySize)>,
        after: Option<(RequestClass, ReadySize)>,
    ) {
        if let Some((class, size)) = before {
            let index = self.0.iter().position(|(c, _)| *c == class);
            debug_assert!(index.is_some(), "no ready size for {class:?}");
            if let Some(index) = index {
                let total = &mut self.0[index].1;
                debug_assert!(
                    total.messages >= size.messages && total.bytes >= size.bytes,
                    "ready size for {class:?} underflows"
                );
                total.messages = total.messages.saturating_sub(size.messages);
                total.bytes = total.bytes.saturating_sub(size.bytes);
                if total.messages == 0 {
                    debug_assert_eq!(total.bytes, 0, "bytes left for {class:?}");
                    self.0.remove(index);
                }
            }
        }
        if let Some((class, size)) = after {
            match self.0.iter_mut().find(|(c, _)| *c == class) {
                Some((_, total)) => {
                    total.messages += size.messages;
                    total.bytes += size.bytes;
                }
                None => {
                    let at = self
                        .0
                        .partition_point(|(c, _)| send_order(c) < send_order(&class));
                    self.0.insert(at, (class, size));
                }
            }
        }
    }
}

fn send_order(class: &RequestClass) -> (bool, u64) {
    (!class.replay, class.assignment_epoch)
}

/// How many messages fit the soft budget when `finished` messages took the
/// round trip.
fn fit(finished: usize, timing: Timing) -> usize {
    // Ahead of the zero check, so a run that finished nothing always drops
    // to one message.
    if finished == 0 {
        return 0;
    }
    if timing.elapsed.is_zero() {
        return usize::MAX;
    }
    let fit = finished as u128 * timing.soft_budget.as_nanos() / timing.elapsed.as_nanos();
    usize::try_from(fit).unwrap_or(usize::MAX)
}

fn limit(run_size: Option<NonZeroUsize>) -> usize {
    run_size.map_or(usize::MAX, NonZeroUsize::get)
}

fn run_size(limit: usize, cap: RunCap) -> Option<NonZeroUsize> {
    if limit == usize::MAX || cap.messages.is_some_and(|cap| limit >= cap.get()) {
        return None;
    }
    NonZeroUsize::new(limit.max(1))
}

#[derive(Default)]
pub struct KeyQueues {
    /// Seeded per map, because routing keys are customer-chosen.
    keys: HashMap<Arc<str>, KeyState, ahash::RandomState>,
    /// Can hold stale keys; `take_runs` skips them.
    ready_keys: VecDeque<Arc<str>>,
    waiting_keys: BTreeSet<(Instant, Arc<str>)>,
    ready_sizes: ReadySizes,
    run_cap: RunCap,
    queued_messages: usize,
    queued_bytes: usize,
    claimed_keys: usize,
}

impl KeyQueues {
    pub fn new(run_cap: RunCap) -> Self {
        Self {
            run_cap,
            ..Self::default()
        }
    }

    pub fn key_count(&self) -> usize {
        self.keys.len()
    }

    pub fn queued_messages(&self) -> usize {
        self.queued_messages
    }

    pub fn queued_bytes(&self) -> usize {
        self.queued_bytes
    }

    pub fn claimed_keys(&self) -> usize {
        self.claimed_keys
    }

    pub fn waiting_keys(&self) -> usize {
        self.waiting_keys.len()
    }

    pub fn next_retry_at(&self) -> Option<Instant> {
        self.waiting_keys.first().map(|(at, _)| *at)
    }

    pub fn has_ready(&self) -> bool {
        !self.ready_sizes.is_empty()
    }

    pub fn ready_sizes(&self) -> &[(RequestClass, ReadySize)] {
        self.ready_sizes.as_slice()
    }

    pub fn push(
        &mut self,
        routing_key: Arc<str>,
        assignment_epoch: u64,
        messages: Vec<SerializedKafkaMessage>,
        now: Instant,
    ) {
        if messages.is_empty() {
            return;
        }
        let bytes = payload_bytes(&messages);
        self.queued_messages += messages.len();
        self.queued_bytes += bytes;
        let class = RequestClass {
            assignment_epoch,
            replay: false,
        };
        let state = match self.keys.get_mut(&*routing_key) {
            Some(state) => state,
            None => self.keys.entry(Arc::clone(&routing_key)).or_default(),
        };
        let was_ready = state.is_ready();
        let before = state.ready_size(self.run_cap);
        state.append(class, messages, now);
        self.ready_sizes
            .replace(before, state.ready_size(self.run_cap));
        if !was_ready && state.is_ready() {
            self.ready_keys.push_back(routing_key);
        }
    }

    pub fn promote_due(&mut self, now: Instant) {
        while let Some((at, _)) = self.waiting_keys.first() {
            if *at > now {
                break;
            }
            let (_, key) = self.waiting_keys.pop_first().expect("checked non-empty");
            if let Some(state) = self.keys.get_mut(&key) {
                let before = state.ready_size(self.run_cap);
                state.retry_at = None;
                self.ready_sizes
                    .replace(before, state.ready_size(self.run_cap));
                if state.is_ready() {
                    self.ready_keys.push_back(key);
                }
            }
        }
    }

    /// Claims ready runs of `class` in ready order until `full` holds for
    /// their total size. Ready keys of other classes keep their place.
    pub fn take_runs(
        &mut self,
        class: RequestClass,
        full: impl Fn(ReadySize) -> bool,
    ) -> Vec<ReadyRun> {
        let mut taken = ReadySize::default();
        let mut runs = Vec::new();
        let mut skipped = Vec::new();
        while !full(taken) {
            let Some(key) = self.next_ready(class, &mut skipped) else {
                break;
            };
            let run = self.claim(key);
            taken += run.size();
            runs.push(run);
        }
        for key in skipped.into_iter().rev() {
            self.ready_keys.push_front(key);
        }
        runs
    }

    fn next_ready(&mut self, class: RequestClass, skipped: &mut Vec<Arc<str>>) -> Option<Arc<str>> {
        while let Some(key) = self.ready_keys.pop_front() {
            match self
                .keys
                .get(&key)
                .and_then(|state| state.ready_size(self.run_cap))
            {
                Some((next, _)) if next == class => return Some(key),
                Some(_) => skipped.push(key),
                None => {}
            }
        }
        None
    }

    fn claim(&mut self, key: Arc<str>) -> ReadyRun {
        let state = self
            .keys
            .get_mut(&key)
            .expect("next_ready returns ready keys");
        let run = state.claim_front(key, self.run_cap);
        let size = run.size();
        self.ready_sizes.replace(Some((run.class, size)), None);
        debug_assert!(self.queued_messages >= size.messages);
        self.queued_messages = self.queued_messages.saturating_sub(size.messages);
        self.queued_bytes = self.queued_bytes.saturating_sub(size.bytes);
        self.claimed_keys += 1;
        run
    }

    pub fn settle(
        &mut self,
        routing_key: &Arc<str>,
        settlement: Settlement,
        now: Instant,
    ) -> Result<Settled, UnclaimedSettle> {
        let unclaimed = || UnclaimedSettle {
            routing_key: routing_key.to_string(),
        };
        let Some(state) = self.keys.get_mut(&**routing_key) else {
            return Err(unclaimed());
        };
        let Some(claim) = state.claim.take() else {
            return Err(unclaimed());
        };
        self.claimed_keys = self.claimed_keys.saturating_sub(1);

        let before = limit(state.run_size);
        let (mut requeued, retry_at) = match settlement {
            Settlement::Done { timing } => {
                // Doubles instead of the fit: other keys fill the request, so
                // it takes about as long whatever this key's size, and the fit
                // would keep a small size from growing.
                if timing.is_some_and(|timing| timing.elapsed < timing.soft_budget) {
                    state.run_size = run_size(before.saturating_mul(2), self.run_cap);
                }
                (Vec::new(), None)
            }
            Settlement::Unfinished {
                messages,
                finished,
                retry_at,
                timing,
            } => {
                if let Some(timing) = timing {
                    state.run_size = run_size(before.min(fit(finished, timing)), self.run_cap);
                }
                (messages, retry_at)
            }
            Settlement::Failed { messages, retry_at } => (messages, Some(retry_at)),
        };
        let after = limit(state.run_size);
        let mut settled = Settled {
            resized: match after.cmp(&before) {
                Ordering::Greater => Some(Direction::Grow),
                Ordering::Less => Some(Direction::Shrink),
                Ordering::Equal => None,
            },
            ..Settled::default()
        };

        if !claim.revoked.is_empty() {
            requeued.retain(|message| {
                !claim.revoked.iter().any(|(topic, partition)| {
                    topic.as_str() == &*message.topic && *partition == message.partition
                })
            });
        }
        if !requeued.is_empty() {
            let bytes = payload_bytes(&requeued);
            self.queued_messages += requeued.len();
            self.queued_bytes += bytes;
            // Ahead of later arrivals and under the run's epoch, so the replay
            // keeps offset order.
            let class = RequestClass {
                assignment_epoch: claim.assignment_epoch,
                replay: true,
            };
            if !state
                .segments
                .front()
                .is_some_and(|front| front.class == class)
            {
                state.segments.push_front(Segment::new(class));
            }
            let front = state
                .segments
                .front_mut()
                .expect("a front segment of the class");
            front.push_front(requeued, now);
            if let Some(at) = retry_at.filter(|at| *at > now) {
                state.retry_at = Some(at);
                self.waiting_keys.insert((at, Arc::clone(routing_key)));
            }
        }

        self.ready_sizes
            .replace(None, state.ready_size(self.run_cap));
        if state.is_idle() {
            self.keys.remove(&**routing_key);
            settled.evicted = true;
            return Ok(settled);
        }
        if state.is_ready() {
            self.ready_keys.push_back(Arc::clone(routing_key));
        }
        Ok(settled)
    }

    pub fn purge(&mut self, revoked: &[(String, i32)]) -> Vec<Arc<str>> {
        let revoked_set: HashSet<(&str, i32)> = revoked
            .iter()
            .map(|(topic, partition)| (topic.as_str(), *partition))
            .collect();
        let mut purged = 0usize;
        let mut purged_bytes = 0usize;
        for (key, state) in self.keys.iter_mut() {
            let before = state.ready_size(self.run_cap);
            if let Some(claim) = &mut state.claim {
                for revocation in revoked {
                    if !claim.revoked.contains(revocation) {
                        claim.revoked.push(revocation.clone());
                    }
                }
            }
            for segment in state.segments.iter_mut() {
                let dropped = segment
                    .retain(|message| !revoked_set.contains(&(&*message.topic, message.partition)));
                purged += dropped.messages;
                purged_bytes += dropped.bytes;
            }
            state
                .segments
                .retain(|segment| !segment.messages.is_empty());
            // The wait was for the requeued messages the revoke just dropped.
            if !state.segments.iter().any(|segment| segment.class.replay) {
                if let Some(at) = state.retry_at.take() {
                    self.waiting_keys.remove(&(at, key.clone()));
                    if state.is_ready() {
                        self.ready_keys.push_back(key.clone());
                    }
                }
            }
            self.ready_sizes
                .replace(before, state.ready_size(self.run_cap));
        }
        self.queued_messages = self.queued_messages.saturating_sub(purged);
        self.queued_bytes = self.queued_bytes.saturating_sub(purged_bytes);

        let evicted_keys: Vec<Arc<str>> = self
            .keys
            .iter()
            .filter(|(_, state)| state.is_idle())
            .map(|(key, _)| key.clone())
            .collect();
        for key in &evicted_keys {
            self.keys.remove(key);
        }
        let keys = &self.keys;
        self.ready_keys
            .retain(|key| keys.get(key).is_some_and(KeyState::is_ready));
        evicted_keys
    }
}

#[cfg(test)]
impl KeyQueues {
    pub fn push_replay(
        &mut self,
        routing_key: Arc<str>,
        assignment_epoch: u64,
        messages: Vec<SerializedKafkaMessage>,
        now: Instant,
    ) {
        assert!(
            !self.keys.contains_key(&routing_key),
            "{routing_key} already has queued messages"
        );
        self.push(Arc::clone(&routing_key), assignment_epoch, messages, now);
        self.ready_keys.retain(|key| *key != routing_key);
        let sent = self.claim(Arc::clone(&routing_key));
        let settlement = Settlement::Failed {
            messages: sent.run.messages,
            retry_at: now,
        };
        self.settle(&routing_key, settlement, now)
            .expect("a claimed key");
    }
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use common_kafka_consumer::{GroupMessage, Partition};

    use rstest::rstest;

    use super::*;
    use crate::batcher::test_support::{message, offsets};

    fn key(routing_key: &str) -> Arc<str> {
        Arc::from(routing_key)
    }

    const FRESH: RequestClass = RequestClass {
        assignment_epoch: 0,
        replay: false,
    };

    const EVICTED: Settled = Settled {
        evicted: true,
        resized: None,
    };

    fn done() -> Settlement {
        Settlement::Done { timing: None }
    }

    fn failure(messages: Vec<SerializedKafkaMessage>, retry_at: Instant) -> Settlement {
        Settlement::Failed { messages, retry_at }
    }

    fn take_all(queues: &mut KeyQueues, now: Instant) -> Vec<ReadyRun> {
        queues.promote_due(now);
        let mut runs = Vec::new();
        while let Some(&(class, _)) = queues.ready_sizes().first() {
            runs.extend(queues.take_runs(class, |_| false));
        }
        runs
    }

    fn claimed(runs: &[ReadyRun]) -> Vec<(&str, Vec<i64>, bool)> {
        runs.iter()
            .map(|run| {
                (
                    &*run.run.routing_key,
                    offsets(&run.run.messages),
                    run.class.replay,
                )
            })
            .collect()
    }

    #[test]
    fn arrivals_for_a_claimed_key_wait_for_its_settle() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(key("a"), 0, vec![message("a", 0, 1)], now);
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![1], false)]
        );

        queues.push(
            key("a"),
            0,
            vec![message("a", 0, 2), message("a", 0, 3)],
            now,
        );
        assert!(
            take_all(&mut queues, now).is_empty(),
            "one run per key is out"
        );

        assert_eq!(
            queues.settle(&key("a"), done(), now),
            Ok(Settled::default())
        );
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![2, 3], false)]
        );
        assert_eq!(queues.settle(&key("a"), done(), now), Ok(EVICTED));
        assert_eq!(queues.key_count(), 0);
    }

    #[test]
    fn keys_past_the_message_limit_stay_unclaimed_and_keep_their_turn() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        for routing_key in ["a", "b", "c"] {
            queues.push(key(routing_key), 0, vec![message(routing_key, 0, 1)], now);
        }

        assert_eq!(
            claimed(&queues.take_runs(FRESH, |taken| taken.messages >= 1)),
            vec![("a", vec![1], false)]
        );
        assert_eq!(queues.claimed_keys(), 1);
        assert_eq!(queues.queued_messages(), 2);
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("b", vec![1], false), ("c", vec![1], false)]
        );
    }

    #[test]
    fn requeued_messages_go_first_as_replay_after_their_retry_time() {
        let now = Instant::now();
        let retry_at = now + Duration::from_millis(100);
        let mut queues = KeyQueues::default();
        queues.push(
            key("a"),
            0,
            vec![message("a", 0, 1), message("a", 0, 2)],
            now,
        );
        take_all(&mut queues, now);
        queues.push(key("a"), 0, vec![message("a", 0, 3)], now);

        let requeued = vec![message("a", 0, 2)];
        assert_eq!(
            queues.settle(&key("a"), failure(requeued, retry_at), now),
            Ok(Settled::default())
        );
        assert!(
            take_all(&mut queues, now).is_empty(),
            "waits for its retry time"
        );
        assert_eq!(queues.next_retry_at(), Some(retry_at));

        assert_eq!(
            claimed(&take_all(&mut queues, retry_at)),
            vec![("a", vec![2], true)]
        );
        queues.settle(&key("a"), done(), retry_at).expect("claimed");
        assert_eq!(
            claimed(&take_all(&mut queues, retry_at)),
            vec![("a", vec![3], false)]
        );
    }

    #[test]
    fn a_run_stops_at_an_epoch_boundary() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(key("a"), 1, vec![message("a", 0, 1)], now);
        queues.push(key("a"), 2, vec![message("a", 0, 2)], now);

        let runs = take_all(&mut queues, now);
        assert_eq!(runs.len(), 1);
        assert_eq!(runs[0].class.assignment_epoch, 1);
        assert_eq!(offsets(&runs[0].run.messages), vec![1]);
    }

    #[test]
    fn a_revoke_drops_queued_messages_and_requeued_messages_of_the_partition() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(
            key("a"),
            0,
            vec![message("a", 0, 1), message("a", 1, 7)],
            now,
        );
        take_all(&mut queues, now);
        queues.push(key("a"), 0, vec![message("a", 0, 2)], now);
        queues.push(key("b"), 0, vec![message("b", 0, 5)], now);

        let evicted = queues.purge(&[("events".to_string(), 0)]);
        assert_eq!(evicted, vec![Arc::<str>::from("b")]);
        assert_eq!(queues.queued_messages(), 0);

        let requeued = vec![message("a", 0, 1), message("a", 1, 7)];
        queues
            .settle(&key("a"), failure(requeued, now), now)
            .expect("claimed");
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![7], true)],
            "only the message of the kept partition returns"
        );
    }

    #[test]
    fn a_revoke_that_drops_the_requeued_messages_ends_their_wait() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(key("a"), 0, vec![message("a", 0, 1)], now);
        take_all(&mut queues, now);
        queues.push(key("a"), 0, vec![message("a", 1, 7)], now);
        let retry_at = now + Duration::from_millis(100);
        queues
            .settle(&key("a"), failure(vec![message("a", 0, 1)], retry_at), now)
            .expect("claimed");

        queues.purge(&[("events".to_string(), 0)]);
        assert_eq!(queues.next_retry_at(), None);
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![7], false)]
        );
    }

    #[test]
    fn a_settle_without_a_claim_is_an_error() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(key("a"), 0, vec![message("a", 0, 1)], now);
        assert!(queues
            .settle(&key("a"), failure(vec![message("a", 0, 1)], now), now)
            .is_err());
        assert_eq!(queues.queued_messages(), 1);
    }

    #[test]
    fn a_key_split_over_groups_is_one_run_and_an_unkeyed_group_gets_its_own_key() {
        let group = |partition: i32, key: Option<&str>, offsets: &[i64]| Group {
            partition: Partition(partition),
            key: key.map(str::to_string),
            messages: offsets
                .iter()
                .map(|&offset| GroupMessage {
                    offset: Offset(offset),
                    message: SerializedKafkaMessage {
                        key: key.map(str::to_string),
                        ..message("unused", partition, offset)
                    },
                })
                .collect(),
        };
        let runs = KeyRun::from_groups(
            vec![
                group(0, Some("a"), &[1]),
                group(1, None, &[5]),
                group(2, Some("a"), &[7]),
            ],
            &HashMap::from([(Partition(0), 4), (Partition(2), 5)]),
        );
        let shapes: Vec<_> = runs
            .iter()
            .map(|run| {
                let generations: Vec<u64> = run.messages.iter().map(|m| m.generation).collect();
                (&*run.routing_key, offsets(&run.messages), generations)
            })
            .collect();
        assert_eq!(
            shapes,
            vec![("a", vec![1, 7], vec![4, 5]), (":1:5", vec![5], vec![0])],
            "each message takes its partition's generation"
        );
    }

    #[test]
    fn pushes_of_one_class_before_a_claim_share_one_segment_and_leave_as_one_run() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(key("a"), 0, vec![message("a", 0, 1)], now);
        queues.push(key("a"), 0, vec![message("a", 0, 2)], now);
        assert_eq!(queues.keys[&key("a")].segments.len(), 1);
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![1, 2], false)]
        );
    }

    #[test]
    fn queued_bytes_follow_messages_through_claim_requeue_and_purge() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(
            key("a"),
            0,
            vec![message("a", 0, 1), message("a", 1, 2)],
            now,
        );
        take_all(&mut queues, now);
        assert_eq!(queues.queued_bytes(), 0);

        let requeued = vec![message("a", 0, 1), message("a", 1, 2)];
        let requeued_bytes = payload_bytes(&requeued);
        queues
            .settle(&key("a"), failure(requeued, now), now)
            .expect("claimed");
        assert_eq!(queues.queued_bytes(), requeued_bytes);

        queues.purge(&[("events".to_string(), 0)]);
        assert_eq!(queues.queued_bytes(), message("a", 1, 2).payload_bytes());
    }

    #[test]
    fn repeated_failures_keep_one_replay_segment_ahead_of_every_later_arrival() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        let failed = || vec![message("a", 0, 1), message("a", 0, 2)];
        queues.push(key("a"), 0, failed(), now);
        take_all(&mut queues, now);
        queues.push(key("a"), 0, vec![message("a", 0, 3)], now);
        queues
            .settle(&key("a"), failure(failed(), now), now)
            .expect("claimed");
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![1, 2], true)]
        );

        queues.push(key("a"), 0, vec![message("a", 0, 4)], now);
        queues
            .settle(&key("a"), failure(failed(), now), now)
            .expect("claimed");
        assert_eq!(queues.queued_messages(), 4);
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![1, 2], true)]
        );
        queues.settle(&key("a"), done(), now).expect("claimed");
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![3, 4], false)]
        );
        assert_eq!(queues.settle(&key("a"), done(), now), Ok(EVICTED));
        assert_eq!(queues.queued_messages(), 0);
        assert_eq!(queues.queued_bytes(), 0);
    }

    const SOFT_BUDGET: Duration = Duration::from_millis(100);
    const CAP: usize = 200;

    fn capped_queues() -> KeyQueues {
        KeyQueues::new(RunCap {
            messages: NonZeroUsize::new(CAP),
            bytes: None,
        })
    }

    fn took(elapsed: Duration) -> Option<Timing> {
        Some(Timing {
            elapsed,
            soft_budget: SOFT_BUDGET,
        })
    }

    enum Outcome {
        Done,
        Unfinished { finished: usize },
        Failed,
    }

    struct Step {
        outcome: Outcome,
        elapsed_ms: u64,
        size: usize,
        resized: Option<Direction>,
    }

    struct AdaptiveCase {
        timed: bool,
        steps: &'static [Step],
    }

    #[rstest]
    #[case::follows_the_time(AdaptiveCase {
        timed: true,
        steps: &[
            Step { outcome: Outcome::Unfinished { finished: 100 }, elapsed_ms: 100, size: 100, resized: Some(Direction::Shrink) },
            Step { outcome: Outcome::Unfinished { finished: 90 }, elapsed_ms: 50, size: 100, resized: None },
            Step { outcome: Outcome::Done, elapsed_ms: 1, size: CAP, resized: Some(Direction::Grow) },
            Step { outcome: Outcome::Done, elapsed_ms: 1, size: CAP, resized: None },
            Step { outcome: Outcome::Unfinished { finished: 50 }, elapsed_ms: 125, size: 40, resized: Some(Direction::Shrink) },
            Step { outcome: Outcome::Done, elapsed_ms: 200, size: 40, resized: None },
            Step { outcome: Outcome::Done, elapsed_ms: 50, size: 80, resized: Some(Direction::Grow) },
            Step { outcome: Outcome::Unfinished { finished: 0 }, elapsed_ms: 100, size: 1, resized: Some(Direction::Shrink) },
            Step { outcome: Outcome::Done, elapsed_ms: 1, size: 2, resized: Some(Direction::Grow) },
            Step { outcome: Outcome::Done, elapsed_ms: 99, size: 4, resized: Some(Direction::Grow) },
            Step { outcome: Outcome::Done, elapsed_ms: 100, size: 4, resized: None },
        ],
    })]
    #[case::rounds_down_and_a_failure_leaves_the_size(AdaptiveCase {
        timed: true,
        steps: &[
            Step { outcome: Outcome::Unfinished { finished: 50 }, elapsed_ms: 120, size: 41, resized: Some(Direction::Shrink) },
            Step { outcome: Outcome::Failed, elapsed_ms: 1, size: 41, resized: None },
            Step { outcome: Outcome::Unfinished { finished: 0 }, elapsed_ms: 0, size: 1, resized: Some(Direction::Shrink) },
            Step { outcome: Outcome::Done, elapsed_ms: 0, size: 2, resized: Some(Direction::Grow) },
        ],
    })]
    #[case::without_a_timing(AdaptiveCase {
        timed: false,
        steps: &[
            Step { outcome: Outcome::Unfinished { finished: 100 }, elapsed_ms: 100, size: CAP, resized: None },
            Step { outcome: Outcome::Unfinished { finished: 0 }, elapsed_ms: 100, size: CAP, resized: None },
            Step { outcome: Outcome::Done, elapsed_ms: 10, size: CAP, resized: None },
        ],
    })]
    fn the_run_size_fits_the_soft_budget_by_the_time_a_run_took(#[case] case: AdaptiveCase) {
        let now = Instant::now();
        let mut queues = capped_queues();
        let backlog = (0..2000).map(|offset| message("a", 0, offset)).collect();
        queues.push(key("a"), 0, backlog, now);

        let mut observed = Vec::new();
        for step in case.steps {
            let mut taken = take_all(&mut queues, now);
            let run = taken.pop().expect("one run");
            let timing = if case.timed {
                took(Duration::from_millis(step.elapsed_ms))
            } else {
                None
            };
            let settlement = match step.outcome {
                Outcome::Done => Settlement::Done { timing },
                Outcome::Unfinished { finished } => Settlement::Unfinished {
                    messages: run.run.messages[finished..].to_vec(),
                    finished,
                    retry_at: None,
                    timing,
                },
                Outcome::Failed => failure(run.run.messages, now),
            };
            let settled = queues.settle(&key("a"), settlement, now).expect("claimed");
            let size = limit(queues.keys[&key("a")].run_size).min(CAP);
            observed.push((size, settled.resized));
        }
        let expected: Vec<_> = case
            .steps
            .iter()
            .map(|step| (step.size, step.resized))
            .collect();
        assert_eq!(observed, expected);
    }

    #[test]
    fn a_requeue_joins_the_rest_of_its_replay() {
        let start = Instant::now();
        let at = |ms| start + Duration::from_millis(ms);
        let mut queues = capped_queues();
        let backlog = (0..2000).map(|offset| message("a", 0, offset)).collect();
        queues.push(key("a"), 0, backlog, at(0));

        let mut runs = Vec::new();
        for (step, finished) in [Some(50), Some(30), None, None, None, None, None]
            .into_iter()
            .enumerate()
        {
            let settled_at = at(100 * (step as u64 + 1));
            let run = take_all(&mut queues, settled_at).pop().expect("one run");
            runs.push((run.run.messages.len(), run.first_arrival));
            let settlement = match finished {
                Some(finished) => Settlement::Unfinished {
                    messages: run.run.messages[finished..].to_vec(),
                    finished,
                    retry_at: None,
                    timing: took(SOFT_BUDGET),
                },
                None => Settlement::Done {
                    timing: took(SOFT_BUDGET),
                },
            };
            queues
                .settle(&key("a"), settlement, settled_at)
                .expect("claimed");
        }
        assert_eq!(
            runs,
            vec![
                (200, at(0)),
                (50, at(100)),
                (30, at(100)),
                (30, at(100)),
                (30, at(100)),
                (30, at(100)),
                (30, at(0)),
            ]
        );
    }

    #[rstest]
    #[case::fit_150(150, &[200, 50, 150, 150, 150, 150])]
    #[case::fit_190(190, &[200, 10, 190, 190, 190, 190])]
    fn a_backlog_leaves_in_runs_of_the_run_size(#[case] finished: usize, #[case] runs: &[usize]) {
        let now = Instant::now();
        let mut queues = capped_queues();
        let backlog = (0..2000).map(|offset| message("a", 0, offset)).collect();
        queues.push(key("a"), 0, backlog, now);

        let first = take_all(&mut queues, now).pop().expect("one run");
        let mut lengths = vec![first.run.messages.len()];
        let unfinished = Settlement::Unfinished {
            messages: first.run.messages[finished..].to_vec(),
            finished,
            retry_at: None,
            timing: took(SOFT_BUDGET),
        };
        queues.settle(&key("a"), unfinished, now).expect("claimed");
        while lengths.len() < runs.len() {
            let run = take_all(&mut queues, now).pop().expect("one run");
            lengths.push(run.run.messages.len());
            let at_the_budget = Settlement::Done {
                timing: took(SOFT_BUDGET),
            };
            queues
                .settle(&key("a"), at_the_budget, now)
                .expect("claimed");
        }
        assert_eq!(lengths, runs);
    }

    #[test]
    fn after_a_split_the_ready_bytes_are_those_of_the_next_messages() {
        let now = Instant::now();
        let mut queues = capped_queues();
        let large = SerializedKafkaMessage {
            value: Some("x".repeat(100)),
            ..message("a", 0, 2)
        };
        let all = vec![message("a", 0, 1), large.clone(), message("a", 0, 3)];
        queues.push(key("a"), 0, all.clone(), now);
        take_all(&mut queues, now);
        let unfinished = Settlement::Unfinished {
            messages: all,
            finished: 0,
            retry_at: None,
            timing: took(SOFT_BUDGET),
        };
        queues.settle(&key("a"), unfinished, now).expect("claimed");
        assert_eq!(
            queues.ready_sizes()[0].1.bytes,
            message("a", 0, 1).payload_bytes()
        );

        take_all(&mut queues, now);
        let slow = Settlement::Done {
            timing: took(SOFT_BUDGET * 2),
        };
        queues.settle(&key("a"), slow, now).expect("claimed");
        assert_eq!(queues.ready_sizes()[0].1.bytes, large.payload_bytes());
    }

    #[test]
    fn a_key_that_went_idle_starts_at_the_run_cap() {
        let now = Instant::now();
        let mut queues = capped_queues();
        queues.push(
            key("a"),
            0,
            vec![message("a", 0, 1), message("a", 0, 2)],
            now,
        );
        take_all(&mut queues, now);
        let unfinished = Settlement::Unfinished {
            messages: vec![message("a", 0, 2)],
            finished: 1,
            retry_at: None,
            timing: took(SOFT_BUDGET * 2),
        };
        queues.settle(&key("a"), unfinished, now).expect("claimed");
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![2], true)]
        );
        let slow = Settlement::Done {
            timing: took(SOFT_BUDGET * 2),
        };
        assert_eq!(queues.settle(&key("a"), slow, now), Ok(EVICTED));

        let backlog = (3..=5).map(|offset| message("a", 0, offset)).collect();
        queues.push(key("a"), 0, backlog, now);
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![3, 4, 5], false)]
        );
    }

    #[test]
    fn a_revoke_inside_a_shortened_run_updates_its_ready_bytes() {
        let now = Instant::now();
        let mut queues = capped_queues();
        let large = SerializedKafkaMessage {
            value: Some("x".repeat(100)),
            ..message("a", 1, 2)
        };
        let all = vec![message("a", 0, 1), large.clone(), message("a", 1, 3)];
        queues.push(key("a"), 0, all.clone(), now);
        take_all(&mut queues, now);
        let unfinished = Settlement::Unfinished {
            messages: all,
            finished: 0,
            retry_at: None,
            timing: took(SOFT_BUDGET),
        };
        queues.settle(&key("a"), unfinished, now).expect("claimed");
        assert_eq!(
            queues.ready_sizes()[0].1.bytes,
            message("a", 0, 1).payload_bytes()
        );

        queues.purge(&[("events".to_string(), 0)]);
        assert_eq!(queues.ready_sizes()[0].1.bytes, large.payload_bytes());
    }

    #[test]
    fn a_key_evicted_by_a_purge_and_pushed_again_is_claimed_once() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(key("a"), 0, vec![message("a", 0, 1)], now);
        queues.push(key("a"), 0, vec![message("a", 0, 2)], now);
        assert_eq!(
            queues.purge(&[("events".to_string(), 0)]),
            vec![Arc::<str>::from("a")]
        );

        queues.push(key("a"), 0, vec![message("a", 1, 5)], now);
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![5], false)]
        );
        assert_eq!(queues.claimed_keys(), 1);
        assert!(take_all(&mut queues, now).is_empty());
    }

    #[test]
    fn a_double_purge_does_not_double_count() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(
            key("a"),
            0,
            vec![message("a", 0, 1), message("a", 1, 2)],
            now,
        );
        queues.purge(&[("events".to_string(), 0)]);
        queues.purge(&[("events".to_string(), 0)]);
        assert_eq!(queues.queued_messages(), 1);
        assert_eq!(queues.queued_bytes(), message("a", 1, 2).payload_bytes());
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![2], false)]
        );
    }

    #[test]
    fn a_partially_revoked_requeue_keeps_waiting_for_its_retry() {
        let now = Instant::now();
        let retry_at = now + Duration::from_millis(100);
        let mut queues = KeyQueues::default();
        let spanning = || vec![message("a", 0, 1), message("a", 1, 7)];
        queues.push(key("a"), 0, spanning(), now);
        take_all(&mut queues, now);
        queues
            .settle(&key("a"), failure(spanning(), retry_at), now)
            .expect("claimed");

        queues.purge(&[("events".to_string(), 0)]);
        assert_eq!(queues.next_retry_at(), Some(retry_at));
        assert!(take_all(&mut queues, now).is_empty());
        assert_eq!(
            claimed(&take_all(&mut queues, retry_at)),
            vec![("a", vec![7], true)]
        );
    }

    #[test]
    fn ready_sizes_count_each_ready_keys_next_run_only() {
        let now = Instant::now();
        let epoch = |assignment_epoch| RequestClass {
            assignment_epoch,
            replay: false,
        };
        let mut queues = KeyQueues::default();
        queues.push(key("a"), 1, vec![message("a", 0, 1)], now);
        queues.push(key("a"), 2, vec![message("a", 0, 2)], now);
        queues.push(key("b"), 1, vec![message("b", 0, 3)], now);
        let size = |messages| ReadySize {
            messages,
            bytes: message("a", 0, 1).payload_bytes() * messages,
        };
        assert_eq!(queues.ready_sizes(), &[(epoch(1), size(2))]);

        queues.take_runs(epoch(1), |_| false);
        assert!(!queues.has_ready(), "a's epoch-2 run waits for its claim");

        queues.settle(&key("a"), done(), now).expect("claimed");
        assert_eq!(queues.ready_sizes(), &[(epoch(2), size(1))]);
    }

    #[test]
    fn a_take_of_one_class_leaves_other_classes_in_their_turn() {
        let now = Instant::now();
        let mut queues = KeyQueues::default();
        queues.push(key("a"), 2, vec![message("a", 0, 1)], now);
        queues.push(key("b"), 1, vec![message("b", 0, 2)], now);
        queues.push(key("c"), 2, vec![message("c", 0, 3)], now);

        let older_epoch = RequestClass {
            assignment_epoch: 1,
            replay: false,
        };
        assert_eq!(
            claimed(&queues.take_runs(older_epoch, |_| false)),
            vec![("b", vec![2], false)]
        );
        assert_eq!(
            claimed(&take_all(&mut queues, now)),
            vec![("a", vec![1], false), ("c", vec![3], false)]
        );
    }

    fn sized(partition: i32, offset: i64, value_bytes: usize) -> SerializedKafkaMessage {
        SerializedKafkaMessage {
            value: Some("x".repeat(value_bytes)),
            ..message("a", partition, offset)
        }
    }

    struct Push {
        epoch: u64,
        messages: &'static [(i32, i64, usize)],
    }

    struct RunCase {
        cap: RunCap,
        pushes: &'static [Push],
        revoke: Option<i32>,
        runs: &'static [&'static [i64]],
    }

    const fn cap(messages: usize, bytes: usize) -> RunCap {
        RunCap {
            messages: NonZeroUsize::new(messages),
            bytes: NonZeroUsize::new(bytes),
        }
    }

    #[rstest]
    #[case::a_backlog_leaves_in_runs_of_the_cap(RunCase {
        cap: cap(2, 0),
        pushes: &[
            Push { epoch: 0, messages: &[(0, 1, 2), (0, 2, 100), (0, 3, 2)] },
            Push { epoch: 0, messages: &[(0, 4, 2), (0, 5, 2)] },
        ],
        revoke: None,
        runs: &[&[1, 2], &[3, 4], &[5]],
    })]
    #[case::the_message_that_reaches_the_byte_cap_is_in_the_run(RunCase {
        cap: cap(0, 10),
        pushes: &[Push { epoch: 0, messages: &[(0, 1, 2), (0, 2, 100), (0, 3, 4), (0, 4, 4), (0, 5, 4)] }],
        revoke: None,
        runs: &[&[1, 2], &[3, 4], &[5]],
    })]
    #[case::a_class_edge_ends_a_run(RunCase {
        cap: cap(10, 0),
        pushes: &[
            Push { epoch: 0, messages: &[(0, 1, 2), (0, 2, 2)] },
            Push { epoch: 1, messages: &[(0, 3, 2), (0, 4, 2)] },
        ],
        revoke: None,
        runs: &[&[1, 2], &[3, 4]],
    })]
    #[case::a_revoke_leaves_runs_of_the_cap(RunCase {
        cap: cap(2, 0),
        pushes: &[Push { epoch: 0, messages: &[(0, 1, 2), (1, 2, 100), (0, 3, 2), (1, 4, 6), (1, 5, 2)] }],
        revoke: Some(0),
        runs: &[&[2, 4], &[5]],
    })]
    fn a_keys_runs_follow_the_run_cap_and_the_ready_size_matches_each(#[case] case: RunCase) {
        let now = Instant::now();
        let mut queues = KeyQueues::new(case.cap);
        for push in case.pushes {
            let messages = push
                .messages
                .iter()
                .map(|&(partition, offset, bytes)| sized(partition, offset, bytes))
                .collect();
            queues.push(key("a"), push.epoch, messages, now);
        }
        if let Some(partition) = case.revoke {
            queues.purge(&[("events".to_string(), partition)]);
        }

        let mut runs = Vec::new();
        while queues.has_ready() {
            let ready = queues.ready_sizes().to_vec();
            let run = take_all(&mut queues, now).pop().expect("one run");
            assert_eq!(ready, vec![(run.class, run.size())]);
            assert_eq!(run.bytes, payload_bytes(&run.run.messages));
            runs.push(offsets(&run.run.messages));
            queues.settle(&key("a"), done(), now).expect("claimed");
        }
        let expected: Vec<Vec<i64>> = case.runs.iter().map(|run| run.to_vec()).collect();
        assert_eq!(runs, expected);
    }

    struct ArrivalPush {
        after_claims: usize,
        arrival_ms: u64,
        messages: &'static [(i32, i64)],
    }

    struct ArrivalCase {
        cap: usize,
        pushes: &'static [ArrivalPush],
        revoke: Option<i32>,
        runs: &'static [(&'static [i64], u64)],
    }

    #[rstest]
    #[case::a_standing_backlog(ArrivalCase {
        cap: 3,
        pushes: &[
            ArrivalPush { after_claims: 0, arrival_ms: 0, messages: &[(0, 1), (0, 2)] },
            ArrivalPush { after_claims: 0, arrival_ms: 10, messages: &[(0, 3), (0, 4)] },
            ArrivalPush { after_claims: 0, arrival_ms: 20, messages: &[(0, 5)] },
            ArrivalPush { after_claims: 1, arrival_ms: 30, messages: &[(0, 6)] },
            ArrivalPush { after_claims: 2, arrival_ms: 50, messages: &[(0, 7)] },
        ],
        revoke: None,
        runs: &[(&[1, 2, 3], 0), (&[4, 5, 6], 10), (&[7], 50)],
    })]
    #[case::a_claim_inside_a_push(ArrivalCase {
        cap: 2,
        pushes: &[
            ArrivalPush { after_claims: 0, arrival_ms: 0, messages: &[(0, 1), (0, 2), (0, 3)] },
            ArrivalPush { after_claims: 0, arrival_ms: 10, messages: &[(0, 4), (0, 5)] },
        ],
        revoke: None,
        runs: &[(&[1, 2], 0), (&[3, 4], 0), (&[5], 10)],
    })]
    #[case::a_revoke_of_a_whole_push(ArrivalCase {
        cap: 10,
        pushes: &[
            ArrivalPush { after_claims: 0, arrival_ms: 0, messages: &[(0, 1), (0, 2)] },
            ArrivalPush { after_claims: 0, arrival_ms: 10, messages: &[(1, 3), (1, 4)] },
        ],
        revoke: Some(0),
        runs: &[(&[3, 4], 10)],
    })]
    fn each_run_reports_the_arrival_of_its_oldest_message(#[case] case: ArrivalCase) {
        let start = Instant::now();
        let at = |ms| start + Duration::from_millis(ms);
        let mut queues = KeyQueues::new(cap(case.cap, 0));
        let push_after = |queues: &mut KeyQueues, claims: usize| {
            for push in case
                .pushes
                .iter()
                .filter(|push| push.after_claims == claims)
            {
                let messages = push
                    .messages
                    .iter()
                    .map(|&(partition, offset)| message("a", partition, offset))
                    .collect();
                queues.push(key("a"), 0, messages, at(push.arrival_ms));
            }
        };
        push_after(&mut queues, 0);
        if let Some(partition) = case.revoke {
            queues.purge(&[("events".to_string(), partition)]);
        }

        let mut runs = Vec::new();
        while queues.has_ready() {
            let run = take_all(&mut queues, at(100)).pop().expect("one run");
            runs.push((offsets(&run.run.messages), run.first_arrival));
            push_after(&mut queues, runs.len());
            queues.settle(&key("a"), done(), at(100)).expect("claimed");
        }
        let expected: Vec<_> = case
            .runs
            .iter()
            .map(|&(offsets, arrival)| (offsets.to_vec(), at(arrival)))
            .collect();
        assert_eq!(runs, expected);
    }
}
