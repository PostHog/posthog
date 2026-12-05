//! Read-only leader mode: the leader's cache, kept current by consuming the changelog
//! instead of producing it. A follower answers reads from that cache and holds no fence.

pub mod freshness;
pub mod handler;
mod reader;

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use dashmap::DashMap;
use personhog_coordination::changelog::warm_sources;
use personhog_coordination::error::{Error as CoordError, Result as CoordResult};
use personhog_coordination::types::{ChangelogConfig, ClusterEndpoint};

use crate::cache::{CacheLookup, CachedPerson, PartitionedCache, PersonCacheKey};
use crate::warming::{changelog_kafka, warm_from_sources, WarmClientPools, WarmingConfig};
use reader::{Reader, Route};

#[derive(Debug, Clone, Copy)]
pub struct FollowConfig {
    /// A partition not confirmed current within this long answers no reads.
    pub staleness_threshold: Duration,
    pub end_check_interval: Duration,
    /// A broker holds a fetch until it has this many bytes, or for the fetch wait.
    pub fetch_min_bytes: u32,
}

/// Why a follower has no answer for a read. The caller reads Postgres instead.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Unanswered {
    /// The partition is not followed here under the caller's changelog config.
    NotFollowed,
    /// The partition is followed and is not confirmed current.
    NotCurrent,
    /// The cache holds no changelog record of the person.
    NotCached,
}

impl Unanswered {
    pub fn label(self) -> &'static str {
        match self {
            Self::NotFollowed => "not_followed",
            Self::NotCurrent => "not_current",
            Self::NotCached => "not_cached",
        }
    }
}

struct Followed {
    /// The changelog config epoch the partition was built under.
    epoch: u64,
    route: Arc<Route>,
    reader: Arc<Reader>,
}

pub struct Follower {
    cfg: FollowConfig,
    warming: WarmingConfig,
    pools: Arc<WarmClientPools>,
    cache: Arc<PartitionedCache>,
    followed: DashMap<u32, Followed>,
    /// The consumer of each cluster a followed partition's live topic is on.
    readers: Mutex<HashMap<Option<ClusterEndpoint>, Arc<Reader>>>,
}

impl Follower {
    pub fn new(
        cfg: FollowConfig,
        warming: WarmingConfig,
        pools: Arc<WarmClientPools>,
        cache: Arc<PartitionedCache>,
    ) -> Self {
        Self {
            cfg,
            warming,
            pools,
            cache,
            followed: DashMap::new(),
            readers: Mutex::new(HashMap::new()),
        }
    }

    fn reader(&self, cluster: Option<&ClusterEndpoint>) -> CoordResult<Arc<Reader>> {
        let mut readers = lock(&self.readers);
        if let Some(reader) = readers.get(&cluster.cloned()) {
            if !reader.failed() {
                return Ok(Arc::clone(reader));
            }
        }
        let reader = Arc::new(Reader::start(
            &changelog_kafka(&self.warming.kafka, cluster),
            &format!("personhog-follow-{}", self.warming.pod_name),
            self.cfg,
            self.warming.recv_timeout,
            self.warming.fetch_watermarks_timeout,
            Arc::clone(&self.cache),
        )?);
        readers.insert(cluster.cloned(), Arc::clone(&reader));
        Ok(reader)
    }

    /// Build the partition with the leader's warm, then keep applying the live changelog
    /// from where the warm stopped. Returns once the partition is current.
    ///
    /// The warm starts at the writer's position, so the cache holds every record Postgres
    /// may not have yet. Callers run one build of a partition at a time.
    pub async fn follow(&self, partition: u32, config: &ChangelogConfig) -> CoordResult<()> {
        self.release(partition);
        let sources = warm_sources(config, partition);
        let live = sources
            .last()
            .ok_or_else(|| CoordError::invalid_state("a warm has no live source".to_string()))?;
        let reader = self.reader(live.cluster.as_ref())?;
        let assigned = i32::try_from(partition).map_err(|_| {
            CoordError::invalid_state(format!("partition {partition} exceeds i32::MAX"))
        })?;
        let range = warm_from_sources(
            &self.warming,
            &self.pools,
            &self.cache,
            None,
            partition,
            &sources,
            false,
        )
        .await?;

        let route = Arc::new(Route::new(
            partition,
            assigned,
            Arc::clone(&live.topic),
            range.end,
        ));
        let followed = Followed {
            epoch: config.epoch,
            route: Arc::clone(&route),
            reader: Arc::clone(&reader),
        };
        self.followed.insert(partition, followed);
        // The pod records a warm only once this returns, and never releases one it did
        // not record, so a caller that gives up must not leave the partition followed.
        let mut abandoned = Abandoned {
            follower: self,
            partition,
            armed: true,
        };
        reader.add(Arc::clone(&route))?;

        // A changelog end that cannot be confirmed is a stalled warm, as a quiet read is.
        let deadline = Instant::now() + self.warming.recv_timeout;
        while !self.is_current(partition) {
            if route.stopped() {
                return Err(CoordError::invalid_state(format!(
                    "partition {partition} stopped following before it was current"
                )));
            }
            if Instant::now() >= deadline {
                return Err(CoordError::invalid_state(format!(
                    "partition {partition} was not confirmed current within {:?}",
                    self.warming.recv_timeout
                )));
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        abandoned.armed = false;
        Ok(())
    }

    /// Stop following and drop the partition's cache.
    pub fn release(&self, partition: u32) {
        if let Some((_, followed)) = self.followed.remove(&partition) {
            let mut released = lock(&followed.route.released);
            *released = true;
            followed.reader.remove(&followed.route);
            // Under the gate, so the reader cannot report after this.
            followed.route.reset_lag();
        }
        self.cache.drop_partition(partition);
    }

    /// Stop following every partition.
    pub fn release_all(&self) {
        let followed: Vec<u32> = self.followed.iter().map(|entry| *entry.key()).collect();
        for partition in followed {
            self.release(partition);
        }
    }

    /// The person as the changelog last had them; a deleted person is their death
    /// document. Postgres has every person a current partition does not hold, unless the
    /// writer is further behind than the cache reaches back.
    ///
    /// `epoch` is the changelog config epoch the caller chose the partition under. A
    /// partition built under another one holds another layout: it has read all of a
    /// sealed topic, so it looks current, and it answers nothing until it is rebuilt.
    pub fn read(
        &self,
        partition: u32,
        key: &PersonCacheKey,
        epoch: u64,
    ) -> Result<CachedPerson, Unanswered> {
        self.read_with_age(partition, key, epoch)
            .map(|(person, _)| person)
    }

    /// `read`, with how long ago the partition last held every committed changelog record.
    /// The age is taken before the person is read, so the person is never older than the
    /// age says.
    pub fn read_with_age(
        &self,
        partition: u32,
        key: &PersonCacheKey,
        epoch: u64,
    ) -> Result<(CachedPerson, Duration), Unanswered> {
        let confirmed_age = {
            let followed = self
                .followed
                .get(&partition)
                .filter(|followed| followed.epoch == epoch)
                .ok_or(Unanswered::NotFollowed)?;
            let age = lock(&followed.route.freshness).confirmed_age(Instant::now());
            age.filter(|age| *age <= self.cfg.staleness_threshold)
                .ok_or(Unanswered::NotCurrent)?
        };
        match self.cache.get(partition, key) {
            CacheLookup::Found(person) => Ok((person, confirmed_age)),
            CacheLookup::PersonNotFound => Err(Unanswered::NotCached),
            CacheLookup::PartitionNotOwned => Err(Unanswered::NotFollowed),
        }
    }

    /// How long ago the partition last held every committed changelog record.
    pub fn confirmed_age(&self, partition: u32) -> Option<Duration> {
        self.followed
            .get(&partition)
            .and_then(|followed| lock(&followed.route.freshness).confirmed_age(Instant::now()))
    }

    /// How many Kafka consumers the followed partitions are read through.
    pub fn consumers(&self) -> usize {
        let held: HashSet<*const Reader> = self
            .followed
            .iter()
            .map(|followed| Arc::as_ptr(&followed.reader))
            .collect();
        held.len()
    }

    /// Whether the partition is still being kept current, however far behind it is.
    pub fn is_following(&self, partition: u32) -> bool {
        self.followed
            .get(&partition)
            .is_some_and(|followed| !followed.route.stopped())
    }

    /// Whether the partition held every committed changelog record within the threshold.
    pub fn is_current(&self, partition: u32) -> bool {
        self.followed.get(&partition).is_some_and(|followed| {
            lock(&followed.route.freshness).is_current(Instant::now(), self.cfg.staleness_threshold)
        })
    }
}

struct Abandoned<'a> {
    follower: &'a Follower,
    partition: u32,
    armed: bool,
}

impl Drop for Abandoned<'_> {
    fn drop(&mut self) {
        if self.armed {
            self.follower.release(self.partition);
        }
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}
