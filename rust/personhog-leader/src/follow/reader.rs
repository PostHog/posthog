//! The one Kafka consumer a follower reads a cluster's changelog through. Every followed
//! partition is assigned to it, so the number of clients and of fetches does not grow
//! with the number of partitions.

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use common_kafka::config::KafkaConfig;
use metrics::{counter, gauge, Counter, Gauge};
use personhog_coordination::error::{Error as CoordError, Result as CoordResult};
use rdkafka::consumer::{Consumer, StreamConsumer};
use rdkafka::error::KafkaError;
use rdkafka::message::{BorrowedMessage, Message};
use rdkafka::{Offset, TopicPartitionList};
use tokio::sync::Notify;
use tokio::task::AbortHandle;

use super::freshness::Freshness;
use super::FollowConfig;
use crate::cache::{CachedPerson, PartitionedCache, PersonCacheKey};
use crate::warming::{decode_record, make_follow_consumer};

/// How often positions are read, which is how a partition moves past the control records
/// that are never delivered.
const POLL_SLICE: Duration = Duration::from_millis(100);

pub(super) struct Route {
    pub partition: u32,
    topic: Arc<str>,
    assigned: i32,
    start: i64,
    pub freshness: Mutex<Freshness>,
    /// Set by a release. Each record is applied under it, so no record lands in the cache
    /// after the release has cleared it.
    pub released: Mutex<bool>,
    stopped: AtomicBool,
    offsets_behind: Gauge,
    confirmed_age_ms: Gauge,
    stops: Counter,
    end_checks_failed: Counter,
}

impl Route {
    /// A route for a partition whose cache holds everything below `start`.
    pub fn new(partition: u32, assigned: i32, topic: Arc<str>, start: i64) -> Self {
        let label: Arc<str> = Arc::from(partition.to_string());
        let mut freshness = Freshness::default();
        freshness.advance(start);
        Self {
            partition,
            topic,
            assigned,
            start,
            freshness: Mutex::new(freshness),
            released: Mutex::new(false),
            stopped: AtomicBool::new(false),
            offsets_behind: gauge!(
                "personhog_follower_offsets_behind",
                "partition" => Arc::clone(&label)
            ),
            confirmed_age_ms: gauge!(
                "personhog_follower_confirmed_age_ms",
                "partition" => Arc::clone(&label)
            ),
            stops: counter!(
                "personhog_follower_stopped_total",
                "partition" => Arc::clone(&label)
            ),
            end_checks_failed: counter!(
                "personhog_follower_end_checks_failed_total",
                "partition" => label
            ),
        }
    }

    pub fn stopped(&self) -> bool {
        self.stopped.load(Ordering::Relaxed)
    }

    /// A pod that released the partition reports zero, so its last reading does not stand
    /// beside the new owner's. The caller holds the release gate.
    pub fn reset_lag(&self) {
        self.offsets_behind.set(0.0);
        self.confirmed_age_ms.set(0.0);
    }

    /// Whether this call stopped the route. Its last lag readings would go on looking
    /// healthy, so they go back to zero as on a release.
    fn mark_stopped(&self) -> bool {
        let _reporting = lock(&self.released);
        if self.stopped.swap(true, Ordering::Relaxed) {
            return false;
        }
        self.reset_lag();
        true
    }

    fn report_lag(&self, behind: Option<i64>, confirmed_age: Option<Duration>) {
        let released = lock(&self.released);
        if *released || self.stopped() {
            return;
        }
        if let Some(behind) = behind {
            self.offsets_behind.set(behind as f64);
        }
        if let Some(age) = confirmed_age {
            self.confirmed_age_ms.set(age.as_secs_f64() * 1000.0);
        }
    }

    fn take(
        &self,
        cache: &PartitionedCache,
        offset: i64,
        payload: Option<&[u8]>,
    ) -> CoordResult<()> {
        if self.stopped() {
            return Ok(());
        }
        // The reader can take a record under the route this one replaced and deliver it
        // here. The rebuilt cache starts past it, so Postgres may hold a newer version.
        if offset < self.start {
            return Ok(());
        }
        if let Some(person) = decode_record(payload, self.partition, offset)? {
            self.apply(cache, person);
        }
        self.advance(offset + 1);
        Ok(())
    }

    /// Everything below `position` has been applied. A stopped route is past a record it
    /// did not apply, so it moves no further and is never confirmed again.
    fn advance(&self, position: i64) {
        if !self.stopped() {
            lock(&self.freshness).advance(position);
        }
    }

    fn apply(&self, cache: &PartitionedCache, person: CachedPerson) {
        let released = lock(&self.released);
        if *released {
            return;
        }
        let key = PersonCacheKey {
            team_id: person.team_id,
            person_id: person.id,
        };
        cache.put_if_newer(self.partition, key, person);
    }
}

type Routes = HashMap<Arc<str>, HashMap<i32, Arc<Route>>>;

struct Shared {
    consumer: StreamConsumer,
    /// Held across every change to the consumer's assignment, so the two never disagree.
    routes: Mutex<Routes>,
    /// Wakes the end check for a route that was just added, which is not built until it
    /// has been confirmed once.
    added: Notify,
    failed: AtomicBool,
    cache: Arc<PartitionedCache>,
    cfg: FollowConfig,
    /// How long a partition may make no progress toward an end it was told of.
    stall: Duration,
    end_check_timeout: Duration,
}

pub(super) struct Reader {
    shared: Arc<Shared>,
    /// The read loop and the end check. Separate tasks, so records waiting to be read
    /// cannot hold the end check up.
    tasks: [AbortHandle; 2],
}

impl Drop for Reader {
    fn drop(&mut self) {
        // Nothing follows through a reader that is gone, so its end is no partition's stop.
        lock(&self.shared.routes).clear();
        for task in &self.tasks {
            task.abort();
        }
    }
}

/// Stops every partition when one of the reader's tasks ends, however it ends. A partition
/// whose reader is gone must not go on looking followed, or nothing rebuilds it.
struct StopOnExit(Arc<Shared>);

impl Drop for StopOnExit {
    fn drop(&mut self) {
        self.0.fail("the follow reader ended");
    }
}

impl Reader {
    pub fn start(
        kafka: &KafkaConfig,
        group_id: &str,
        cfg: FollowConfig,
        stall: Duration,
        end_check_timeout: Duration,
        cache: Arc<PartitionedCache>,
    ) -> CoordResult<Self> {
        let consumer = make_follow_consumer(kafka, group_id)
            .map_err(|e| CoordError::invalid_state(format!("create the follow client: {e}")))?;
        let shared = Arc::new(Shared {
            consumer,
            routes: Mutex::new(HashMap::new()),
            added: Notify::new(),
            failed: AtomicBool::new(false),
            cache,
            cfg,
            stall,
            end_check_timeout,
        });
        let tasks = [
            tokio::spawn(read(Arc::clone(&shared))).abort_handle(),
            tokio::spawn(confirm(Arc::clone(&shared))).abort_handle(),
        ];
        Ok(Self { shared, tasks })
    }

    /// Whether the consumer died. A dead reader follows nothing, and is replaced.
    pub fn failed(&self) -> bool {
        self.shared.failed.load(Ordering::Relaxed)
    }

    pub fn add(&self, route: Arc<Route>) -> CoordResult<()> {
        let mut assignment = TopicPartitionList::new();
        assignment
            .add_partition_offset(&route.topic, route.assigned, Offset::Offset(route.start))
            .map_err(|e| CoordError::invalid_state(format!("follow assignment: {e}")))?;
        let mut routes = lock(&self.shared.routes);
        if self.failed() {
            return Err(CoordError::invalid_state(
                "the follow client stopped".to_string(),
            ));
        }
        self.shared
            .consumer
            .incremental_assign(&assignment)
            .map_err(|e| CoordError::invalid_state(format!("follow assign: {e}")))?;
        routes
            .entry(Arc::clone(&route.topic))
            .or_default()
            .insert(route.assigned, route);
        self.shared.added.notify_one();
        Ok(())
    }

    pub fn remove(&self, route: &Arc<Route>) {
        self.shared.unassign(route);
    }
}

impl Shared {
    fn route(&self, topic: &str, partition: i32) -> Option<Arc<Route>> {
        lock(&self.routes)
            .get(topic)
            .and_then(|partitions| partitions.get(&partition))
            .cloned()
    }

    fn snapshot(&self) -> Vec<Arc<Route>> {
        lock(&self.routes)
            .values()
            .flat_map(|partitions| partitions.values().cloned())
            .collect()
    }

    /// Stop reading the route's partition, unless a later route has taken its place.
    fn unassign(&self, route: &Arc<Route>) {
        let mut routes = lock(&self.routes);
        let Some(partitions) = routes.get_mut(&route.topic) else {
            return;
        };
        if !partitions
            .get(&route.assigned)
            .is_some_and(|current| Arc::ptr_eq(current, route))
        {
            return;
        }
        partitions.remove(&route.assigned);
        if partitions.is_empty() {
            routes.remove(&route.topic);
        }
        let mut assignment = TopicPartitionList::new();
        assignment.add_partition(&route.topic, route.assigned);
        if let Err(e) = self.consumer.incremental_unassign(&assignment) {
            tracing::warn!(partition = route.partition, error = %e, "could not unassign a followed partition");
        }
    }

    fn stop(&self, route: &Arc<Route>, why: &str) {
        if !route.mark_stopped() {
            return;
        }
        route.stops.increment(1);
        tracing::error!(
            partition = route.partition,
            why,
            "stopped following the changelog"
        );
        self.unassign(route);
    }

    fn fail(&self, why: &str) {
        self.failed.store(true, Ordering::Relaxed);
        for route in self.snapshot() {
            self.stop(&route, why);
        }
    }

    fn deliver(&self, message: &BorrowedMessage<'_>) {
        let Some(route) = self.route(message.topic(), message.partition()) else {
            return;
        };
        if let Err(e) = route.take(&self.cache, message.offset(), message.payload()) {
            self.stop(&route, &e.to_string());
        }
    }

    fn advance_to_positions(&self) -> CoordResult<()> {
        let positions = self
            .consumer
            .position()
            .map_err(|e| CoordError::invalid_state(format!("follow position: {e}")))?;
        let routes = lock(&self.routes);
        for element in positions.elements() {
            let Offset::Offset(position) = element.offset() else {
                continue;
            };
            let route = routes
                .get(element.topic())
                .and_then(|partitions| partitions.get(&element.partition()));
            if let Some(route) = route {
                route.advance(position);
            }
        }
        Ok(())
    }

    /// One past the last record a reader can see in each route's partition. The client
    /// reads committed transactions only, so this is the last stable offset.
    async fn ends(
        self: &Arc<Self>,
        routes: &[Arc<Route>],
    ) -> CoordResult<HashMap<(Arc<str>, i32), i64>> {
        let mut asked = TopicPartitionList::new();
        for route in routes {
            asked
                .add_partition_offset(&route.topic, route.assigned, Offset::End)
                .map_err(|e| CoordError::invalid_state(format!("end check list: {e}")))?;
        }
        let shared = Arc::clone(self);
        let answered = tokio::task::spawn_blocking(move || {
            shared
                .consumer
                .offsets_for_times(asked, shared.end_check_timeout)
        })
        .await
        .map_err(|e| CoordError::invalid_state(format!("end check join: {e}")))?
        .map_err(|e| CoordError::invalid_state(format!("end check: {e}")))?;
        let mut ends = HashMap::new();
        for route in routes {
            let end = answered
                .find_partition(&route.topic, route.assigned)
                .filter(|element| element.error().is_ok())
                .map(|element| element.offset());
            if let Some(Offset::Offset(end)) = end {
                ends.insert((Arc::clone(&route.topic), route.assigned), end);
            }
        }
        Ok(ends)
    }
}

async fn read(shared: Arc<Shared>) {
    let _stop = StopOnExit(Arc::clone(&shared));
    let mut positions_read = Instant::now();
    loop {
        if shared.failed.load(Ordering::Relaxed) {
            return;
        }
        match tokio::time::timeout(POLL_SLICE, shared.consumer.recv()).await {
            Ok(Ok(message)) => {
                shared.deliver(&message);
                drop(message);
                // `recv` is ready for as long as records are queued and never yields, so a
                // backlog would keep the worker from every other task.
                tokio::task::coop::consume_budget().await;
            }
            // librdkafka handles a non-fatal error itself and keeps its fetch positions. A
            // partition that stops moving because of one is stopped by the stall rule.
            Ok(Err(KafkaError::MessageConsumption(code))) => {
                if let Some((fatal, reason)) = shared.consumer.client().fatal_error() {
                    shared.fail(&format!(
                        "the follow client is in a fatal state ({fatal:?}): {reason}"
                    ));
                    return;
                }
                counter!(
                    "personhog_follower_transient_errors_total",
                    "code" => Arc::<str>::from(format!("{code:?}"))
                )
                .increment(1);
                tracing::warn!(error = %code, "non-fatal consumer error while following; riding it out");
                tokio::time::sleep(POLL_SLICE).await;
            }
            Ok(Err(e)) => {
                shared.fail(&format!("follow recv: {e}"));
                return;
            }
            Err(_) => {}
        }
        // On a timer and not only when the log is quiet: one busy partition would
        // otherwise hold every quiet one short of its end.
        if positions_read.elapsed() >= POLL_SLICE {
            if let Err(e) = shared.advance_to_positions() {
                shared.fail(&e.to_string());
                return;
            }
            positions_read = Instant::now();
        }
    }
}

async fn confirm(shared: Arc<Shared>) {
    let _stop = StopOnExit(Arc::clone(&shared));
    let mut tick = tokio::time::interval(shared.cfg.end_check_interval);
    // After a slow check the missed ones are skipped, not fired in a burst.
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        tokio::select! {
            _ = tick.tick() => {}
            () = shared.added.notified() => {}
        }
        if shared.failed.load(Ordering::Relaxed) {
            return;
        }
        let mut routes = shared.snapshot();
        let now = Instant::now();
        routes.retain(|route| {
            // The stall rule of a bounded read, for a reader with no fixed end.
            let stalled = lock(&route.freshness).stalled(now, shared.stall);
            if stalled {
                shared.stop(route, "the reader stalled short of the log's end");
            }
            !stalled
        });
        if routes.is_empty() {
            continue;
        }
        let asked_at = Instant::now();
        let ends = shared.ends(&routes).await;
        if let Err(e) = &ends {
            tracing::warn!(error = %e, "changelog end check failed");
        }
        let ends = ends.unwrap_or_default();
        for route in &routes {
            let end = ends.get(&(Arc::clone(&route.topic), route.assigned));
            let (behind, confirmed_age) = {
                let mut freshness = lock(&route.freshness);
                let behind = end.map(|end| {
                    freshness.observe_end(asked_at, *end);
                    freshness.behind(*end)
                });
                (behind, freshness.confirmed_age(Instant::now()))
            };
            if behind.is_none() {
                route.end_checks_failed.increment(1);
            }
            route.report_lag(behind, confirmed_age);
        }
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

#[cfg(test)]
mod tests {
    use personhog_proto::personhog::types::v1::Person;
    use prost::Message as ProtoMessage;

    use super::*;
    use crate::cache::CacheLookup;

    const KEY: PersonCacheKey = PersonCacheKey {
        team_id: 1,
        person_id: 7,
    };

    fn record(version: i64) -> Vec<u8> {
        Person {
            id: 7,
            team_id: 1,
            uuid: "00000000-0000-0000-0000-000000000007".to_string(),
            properties: b"{}".to_vec(),
            version,
            ..Default::default()
        }
        .encode_to_vec()
    }

    fn serving_cache() -> PartitionedCache {
        let cache = PartitionedCache::new(1 << 20);
        cache.begin_warm_partition(0);
        cache.publish_warmed_partition(0);
        cache
    }

    fn held_version(cache: &PartitionedCache) -> Option<i64> {
        match cache.get(0, &KEY) {
            CacheLookup::Found(person) => Some(person.version),
            _ => None,
        }
    }

    #[test]
    fn a_record_applied_after_a_release_leaves_nothing_behind() {
        let cache = serving_cache();
        let route = Route::new(0, 0, Arc::from("topic"), 0);

        *lock(&route.released) = true;
        route.take(&cache, 0, Some(&record(3))).expect("a record");

        assert_eq!(held_version(&cache), None);
    }

    #[test]
    fn a_stopped_route_takes_no_record_and_does_not_move() {
        let cache = serving_cache();
        let route = Route::new(0, 0, Arc::from("topic"), 0);

        route.stopped.store(true, Ordering::Relaxed);
        route.take(&cache, 0, Some(&record(3))).expect("a record");
        route.advance(5);

        assert_eq!(held_version(&cache), None);
        assert_eq!(lock(&route.freshness).behind(5), 5);
    }

    #[test]
    fn a_record_from_before_the_routes_start_is_not_applied() {
        let cache = serving_cache();
        // The partition was rebuilt from offset 71. A record the reader took at offset 50,
        // under the route this one replaced, is older than what Postgres holds.
        let route = Route::new(0, 0, Arc::from("topic"), 71);

        route.take(&cache, 50, Some(&record(5))).expect("a record");
        let after_the_old_record = held_version(&cache);
        route.take(&cache, 71, Some(&record(6))).expect("a record");

        assert_eq!(after_the_old_record, None);
        assert_eq!(held_version(&cache), Some(6));
    }
}
