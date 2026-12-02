//! The read side of the PK index in an upsert: deciding candidate files before the
//! partition workers run.
//!
//! For each candidate file, in order: the probe cache decides it; else a valid entry of
//! a segment decides it; else it is unknown and the worker probes it as without the
//! index. The segments read are those named by the candidates, plus, for a partition
//! with a candidate whose name names no segment (a file of another writer), those named
//! by every live file of the partition: that is where an earlier upsert put the learned
//! entry of such a file. A named file whose own segment has no entry for it gets a learned
//! entry the same way, so a second phase reads those segments for its partition too. An
//! upsert that removes the last of those live files copies the entries it used from such
//! a segment into its own ([`Carry`]).
//!
//! An entry decides a file only when it is about exactly that live file: same decoded
//! path, same size, the Add's `numRecords` equal to the entry's row count, the same
//! partition, and (checked by the reader) the same hash scheme and key signature. Any
//! other case leaves the file to the probe, so the index can only ever cost a probe,
//! never skip a file that holds a source key, unless an entry is missing a hash of its
//! file. Shadow mode exists to catch that case.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Instant;

use deltalake::ObjectStore;
use futures::StreamExt;

use super::format::{Entry, EntryKind, Partition, MAX_FOOTER_BYTES};
use super::metrics;
use super::naming::{parse_data_file, SegmentId};
use super::read::{read_segment_tail, ReadError, SegmentRead, TAIL_HINT};
use super::write::{Fallbacks, IndexPool, IndexedEntry, UpsertIndex};
use crate::pkhash::index_derived_signature;
use crate::probecache::{file_key, sorted_intersect, PoolShare, ProbeCache};
use crate::upsert::{Budgets, FetchPermit};

/// How planning decided a candidate file.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) enum IndexDecision {
    /// Not decided at planning time (index reads off): the worker checks the probe cache
    /// and probes as without the index.
    #[default]
    Undecided,
    /// The probe cache decided: `hit` is whether the file may hold a source key.
    Cache { hit: bool },
    /// A valid index entry decided.
    Index { hit: bool },
    /// Neither could; the worker probes the file. The reason is a metric label.
    Unknown(&'static str),
}

/// A candidate file, as planning sees it.
#[derive(Debug, Clone)]
pub(crate) struct CandidateFile<'a> {
    /// URL-decoded path relative to the table root.
    pub(crate) path: &'a str,
    pub(crate) size: u64,
    /// `numRecords` of the file's Add stats.
    pub(crate) num_records: Option<u64>,
    pub(crate) partition: Partition,
}

/// The candidates of one touched partition.
#[derive(Debug)]
pub(crate) struct PartitionPlan<'a> {
    /// Sorted, deduplicated scheme-1 hashes of the partition's matchable source keys
    /// (of every source key, shared by all partitions, in an upsert that matches across
    /// partitions). Empty: nothing can match, and planning leaves the partition alone.
    pub(crate) source_hashes: Arc<[u64]>,
    pub(crate) candidates: Vec<CandidateFile<'a>>,
    /// Segments named by every live file of the partition, candidates or not, each with
    /// the number of live files of the partition that name it.
    pub(crate) live_segments: Vec<(SegmentId, usize)>,
}

/// The probe cache as planning uses it.
pub(crate) struct CacheLookup<'a> {
    pub(crate) cache: &'a ProbeCache,
    pub(crate) table_url: &'a str,
    pub(crate) signature: u64,
}

/// What planning read and decided.
#[derive(Debug, Default)]
pub(crate) struct ReadStats {
    pub(crate) segments_read: usize,
    pub(crate) requests: usize,
    pub(crate) bytes_read: u64,
    pub(crate) read_ms: u64,
    pub(crate) cache_hits: usize,
    pub(crate) index_hits: usize,
    pub(crate) index_misses: usize,
    pub(crate) unknown: usize,
    pub(crate) fallbacks: Fallbacks,
}

/// Undecided candidates by path, as `(plan, candidate)` indexes.
type Pending<'k> = HashMap<&'k str, Vec<(usize, usize)>>;

/// The partitions whose blocks to read, by segment.
type Wanted = HashMap<SegmentId, HashSet<Partition>>;

/// Decide the candidates of `plans`; the result is aligned with `plans[i].candidates`.
/// Never fails: anything that goes wrong leaves files to the probe.
///
/// Reads in two phases. The first reads the segment each candidate names, and every live
/// segment of a partition with an unnamed candidate. A named file can still lack an entry
/// in its own segment (its writer dropped it, or the segment is unreadable); an earlier
/// upsert that probed it put a learned entry in that upsert's segment, which only the
/// live files of the partition name. So when the first phase leaves such files, the second
/// reads the other live segments of their partitions, once each, skipping every block the
/// first phase already read or tried to: the first phase matched each block it read
/// against every candidate, so reading one again could decide nothing new.
pub(crate) async fn resolve(
    store: &Arc<dyn ObjectStore>,
    index: &UpsertIndex,
    plans: &[PartitionPlan<'_>],
    cache: Option<CacheLookup<'_>>,
    budgets: &Budgets,
    concurrency: usize,
) -> (Vec<Vec<IndexDecision>>, ReadStats, Carry) {
    let started = Instant::now();
    let mut state = Resolver::new(plans, index.mode == super::PkIndexMode::On);

    // Cache first, then the files the cache does not know, by path.
    let mut pending: Pending<'_> = HashMap::new();
    let mut wanted: Wanted = HashMap::new();
    for (i, plan) in plans.iter().enumerate() {
        if plan.source_hashes.is_empty() {
            continue;
        }
        let mut unnamed: HashSet<&Partition> = HashSet::new();
        for (j, c) in plan.candidates.iter().enumerate() {
            if let Some(lookup) = &cache {
                let key = file_key(lookup.table_url, c.path);
                let cached = lookup.cache.get(&key, lookup.signature).or_else(|| {
                    state.trust_index.then(|| {
                        lookup
                            .cache
                            .get(&key, index_derived_signature(lookup.signature))
                    })?
                });
                if let Some(hashes) = cached {
                    let hit = sorted_intersect(&plan.source_hashes, &hashes);
                    state.decisions[i][j] = IndexDecision::Cache { hit };
                    continue;
                }
            }
            pending.entry(c.path).or_default().push((i, j));
            match parse_data_file(c.path) {
                Some((segment, _)) => {
                    wanted
                        .entry(segment)
                        .or_default()
                        .insert(c.partition.clone());
                }
                None => {
                    unnamed.insert(&c.partition);
                }
            }
        }
        if !unnamed.is_empty() {
            for (segment, _) in &plan.live_segments {
                let parts = wanted.entry(*segment).or_default();
                parts.extend(unnamed.iter().map(|p| (*p).clone()));
            }
        }
    }

    let read = wanted.clone();
    let reader = SegmentReader {
        store,
        index,
        cache: cache.as_ref(),
        budgets,
        concurrency,
    };
    reader.read(&mut state, wanted, &pending).await;
    let (pending, wanted) = state.second_phase(&pending, &read);
    if !wanted.is_empty() {
        reader.read(&mut state, wanted, &pending).await;
    }
    state.finish(started)
}

/// What both read phases share: where and how to read segments.
struct SegmentReader<'r, 'c> {
    store: &'r Arc<dyn ObjectStore>,
    index: &'r UpsertIndex,
    cache: Option<&'r CacheLookup<'c>>,
    budgets: &'r Budgets,
    concurrency: usize,
}

impl SegmentReader<'_, '_> {
    /// Read the blocks of `wanted` and decide the candidates of `pending` their valid
    /// entries are about.
    async fn read(&self, state: &mut Resolver<'_, '_>, wanted: Wanted, pending: &Pending<'_>) {
        let (store, index, budgets) = (self.store, self.index, self.budgets);
        let reads = futures::stream::iter(wanted)
            .map(|(segment, parts)| read_one(store, segment, index.signature, parts, budgets))
            .buffer_unordered(self.concurrency.max(1));
        futures::pin_mut!(reads);
        while let Some((segment, result, permit)) = reads.next().await {
            state.stats.segments_read += 1;
            match result {
                Ok(read) => state.absorb(segment, read, pending, index, self.cache),
                Err(e) => {
                    metrics::segment_read(e.kind, 0);
                    tracing::debug!(%segment, error = %e, "pk index: segment not used");
                    state.segment_errors.insert(segment, e.kind);
                }
            }
            drop(permit);
        }
    }
}

/// The decisions of [`resolve`] while its reads run.
struct Resolver<'p, 'a> {
    plans: &'p [PartitionPlan<'a>],
    namers: Vec<Namers>,
    decisions: Vec<Vec<IndexDecision>>,
    /// Why a valid-looking entry of a still undecided candidate was refused.
    reasons: HashMap<(usize, usize), &'static str>,
    segment_errors: HashMap<SegmentId, &'static str>,
    /// Mode `On`: index misses warm the probe cache and decide files.
    trust_index: bool,
    carry: CarryBuilder,
    stats: ReadStats,
}

impl<'p, 'a> Resolver<'p, 'a> {
    fn new(plans: &'p [PartitionPlan<'a>], trust_index: bool) -> Self {
        Self {
            plans,
            namers: plans.iter().map(Namers::of).collect(),
            decisions: plans
                .iter()
                .map(|p| vec![IndexDecision::Undecided; p.candidates.len()])
                .collect(),
            reasons: HashMap::new(),
            segment_errors: HashMap::new(),
            trust_index,
            carry: CarryBuilder::new(trust_index),
            stats: ReadStats::default(),
        }
    }

    /// Decide the candidates of `pending` from the valid entries of `read`.
    fn absorb(
        &mut self,
        segment: SegmentId,
        mut read: SegmentRead,
        pending: &Pending<'_>,
        index: &UpsertIndex,
        cache: Option<&CacheLookup<'_>>,
    ) {
        let plans = self.plans;
        metrics::segment_read("ok", read.bytes_read);
        self.stats.requests += read.requests as usize;
        self.stats.bytes_read += read.bytes_read;
        let mut warm_entries: Vec<(usize, usize)> = Vec::new();
        let mut valid: Vec<(usize, usize, usize, usize)> = Vec::new();
        for (b, block) in read.blocks.iter().enumerate() {
            for (e, entry) in block.entries.iter().enumerate() {
                let Some(slots) = pending.get(entry.path.as_str()) else {
                    continue;
                };
                let mut keep_for_cache = false;
                for &(i, j) in slots {
                    match validate(&plans[i].candidates[j], &block.partition, entry) {
                        Ok(()) => {
                            valid.push((b, e, i, j));
                            if self.decisions[i][j] != IndexDecision::Undecided {
                                continue;
                            }
                            let hit = sorted_intersect(&plans[i].source_hashes, &entry.hashes);
                            self.decisions[i][j] = IndexDecision::Index { hit };
                            keep_for_cache |= !hit;
                        }
                        Err(reason) => {
                            if self.decisions[i][j] == IndexDecision::Undecided {
                                self.reasons.entry((i, j)).or_insert(reason);
                            }
                        }
                    }
                }
                if keep_for_cache {
                    warm_entries.push((b, e));
                }
            }
        }
        // Every candidate that names this segment is decided now, if its own entry is
        // here, so whether the segment can lose its last live name is known.
        for (b, e, i, j) in valid {
            let entry = &read.blocks[b].entries[e];
            self.carry.note(
                segment,
                (i, j),
                &read.blocks[b].partition,
                entry,
                &self.decisions,
                plans,
                &self.namers,
                &index.pool,
                &mut self.stats.fallbacks,
            );
        }
        // Shadow mode keeps the cache to what probes saw, so that the probe keeps
        // checking the index instead of trusting a cache the index filled.
        if let (true, Some(lookup)) = (self.trust_index, cache) {
            for (b, e) in warm_entries {
                let entry = &mut read.blocks[b].entries[e];
                lookup.cache.insert(
                    file_key(lookup.table_url, &entry.path),
                    index_derived_signature(lookup.signature),
                    std::mem::take(&mut entry.hashes),
                );
            }
        }
    }

    /// The candidates the second phase looks up, and the blocks it reads: the named
    /// candidates still undecided with no refused entry (their own segment has no entry
    /// or could not be read), and the blocks of their partitions in the partitions' live
    /// segments that the first phase neither read nor failed to read.
    fn second_phase<'k>(&self, pending: &Pending<'k>, read: &Wanted) -> (Pending<'k>, Wanted) {
        let mut lookups: Pending<'k> = HashMap::new();
        let mut wanted: Wanted = HashMap::new();
        for (path, slots) in pending {
            if parse_data_file(path).is_none() {
                continue;
            }
            for &(i, j) in slots {
                if self.decisions[i][j] != IndexDecision::Undecided
                    || self.reasons.contains_key(&(i, j))
                {
                    continue;
                }
                lookups.entry(*path).or_default().push((i, j));
                let partition = &self.plans[i].candidates[j].partition;
                for (segment, _) in &self.plans[i].live_segments {
                    let done = self.segment_errors.contains_key(segment)
                        || read.get(segment).is_some_and(|p| p.contains(partition));
                    if !done {
                        wanted
                            .entry(*segment)
                            .or_default()
                            .insert(partition.clone());
                    }
                }
            }
        }
        (lookups, wanted)
    }

    fn finish(mut self, started: Instant) -> (Vec<Vec<IndexDecision>>, ReadStats, Carry) {
        let mut stats = std::mem::take(&mut self.stats);
        for (i, plan) in self.plans.iter().enumerate() {
            if plan.source_hashes.is_empty() {
                continue;
            }
            for (j, c) in plan.candidates.iter().enumerate() {
                if self.decisions[i][j] != IndexDecision::Undecided {
                    continue;
                }
                let own = parse_data_file(c.path).map(|(s, _)| s);
                let reason = self
                    .reasons
                    .get(&(i, j))
                    .copied()
                    .or_else(|| own.and_then(|s| self.segment_errors.get(&s).copied()))
                    .unwrap_or(if own.is_some() { "no_entry" } else { "unnamed" });
                stats.fallbacks.note(reason);
                self.decisions[i][j] = IndexDecision::Unknown(reason);
            }
        }

        for d in self.decisions.iter().flatten() {
            match d {
                IndexDecision::Cache { .. } => stats.cache_hits += 1,
                IndexDecision::Index { hit: true } => stats.index_hits += 1,
                IndexDecision::Index { hit: false } => stats.index_misses += 1,
                IndexDecision::Unknown(_) => stats.unknown += 1,
                IndexDecision::Undecided => {}
            }
        }
        metrics::files("cache_hit", stats.cache_hits);
        metrics::files("index_hit", stats.index_hits);
        metrics::files("index_miss", stats.index_misses);
        metrics::files("unknown", stats.unknown);
        stats.read_ms = started.elapsed().as_millis() as u64;
        (self.decisions, stats, self.carry.finish())
    }
}

/// Why `entry` may not decide candidate `c`, if it may not. The reader already checked
/// the hash scheme and the key signature.
fn validate(
    c: &CandidateFile<'_>,
    partition: &Partition,
    entry: &Entry,
) -> Result<(), &'static str> {
    if *partition != c.partition {
        return Err("partition");
    }
    if entry.file_size != c.size {
        return Err("size");
    }
    match c.num_records {
        None => Err("no_num_records"),
        Some(n) if n != entry.num_rows => Err("row_count"),
        Some(_) => Ok(()),
    }
}

/// The candidates of one plan that name each segment, and how many live files of the
/// partition name it.
struct Namers {
    candidates: HashMap<SegmentId, Vec<usize>>,
    live: HashMap<SegmentId, usize>,
}

impl Namers {
    fn of(plan: &PartitionPlan<'_>) -> Self {
        let mut candidates: HashMap<SegmentId, Vec<usize>> = HashMap::new();
        if !plan.source_hashes.is_empty() {
            for (j, c) in plan.candidates.iter().enumerate() {
                if let Some((segment, _)) = parse_data_file(c.path) {
                    candidates.entry(segment).or_default().push(j);
                }
            }
        }
        Self {
            candidates,
            live: plan.live_segments.iter().copied().collect(),
        }
    }
}

/// Whether a candidate with this decision stays live through the upsert whatever the
/// probe finds: the worker reads it only to compare (`Shadow`) or not at all.
fn stays_live(decision: IndexDecision, trust_index: bool) -> bool {
    match decision {
        IndexDecision::Cache { hit } => !hit,
        IndexDecision::Index { hit } => trust_index && !hit,
        IndexDecision::Undecided | IndexDecision::Unknown(_) => false,
    }
}

/// What planning knows about carrying the entry of one candidate.
enum SlotCarry {
    /// A segment that stays reachable holds a valid entry for the file.
    Reachable,
    /// The entry is kept in `CarryBuilder::files` at this index.
    Kept(usize),
    /// The entry could not be kept.
    Dropped,
}

/// Collects, while planning reads segments, the valid entries that the upsert may have to
/// copy into its own segment ([`Carry`]).
struct CarryBuilder {
    trust_index: bool,
    /// `None`: the segment stays reachable in the plan's partition. `Some(g)`: it may
    /// not, and `groups[g]` lists its candidate names.
    judged: HashMap<(usize, SegmentId), Option<usize>>,
    groups: Vec<Vec<String>>,
    slots: HashMap<(usize, usize), SlotCarry>,
    files: Vec<Option<CarryFile>>,
}

impl CarryBuilder {
    fn new(trust_index: bool) -> Self {
        Self {
            trust_index,
            judged: HashMap::new(),
            groups: Vec::new(),
            slots: HashMap::new(),
            files: Vec::new(),
        }
    }

    /// `entry` of `segment` is valid for candidate `slot`. Keep a copy when the file
    /// can stay live while every live file of its partition that names the segment is
    /// removed. Must run after every entry of `segment` has decided its candidates.
    #[allow(clippy::too_many_arguments)]
    fn note(
        &mut self,
        segment: SegmentId,
        slot: (usize, usize),
        partition: &Partition,
        entry: &Entry,
        decisions: &[Vec<IndexDecision>],
        plans: &[PartitionPlan<'_>],
        namers: &[Namers],
        pool: &Arc<IndexPool>,
        fallbacks: &mut Fallbacks,
    ) {
        let (i, j) = slot;
        if matches!(self.slots.get(&slot), Some(SlotCarry::Reachable)) {
            return;
        }
        let own = parse_data_file(plans[i].candidates[j].path).map(|(s, _)| s);
        let group = if own == Some(segment) {
            None
        } else {
            self.judge(i, segment, decisions, plans, namers)
        };
        let Some(group) = group else {
            if let Some(SlotCarry::Kept(f)) = self.slots.insert(slot, SlotCarry::Reachable) {
                self.files[f] = None;
            }
            return;
        };
        // An index hit is rewritten, so it needs no copied entry. A hash collision can keep
        // such a file live; it then only loses this entry and is probed next time.
        if self.trust_index && decisions[i][j] == (IndexDecision::Index { hit: true }) {
            return;
        }
        match self.slots.get(&slot) {
            Some(SlotCarry::Kept(f)) => {
                if let Some(file) = self.files[*f].as_mut() {
                    file.sources.push(group);
                }
            }
            Some(SlotCarry::Dropped | SlotCarry::Reachable) => {}
            None => {
                let kept = PoolShare::reserve(pool.clone(), entry.hashes.len() * 8).map(|share| {
                    CarryFile {
                        partition: partition.clone(),
                        entry: Entry {
                            kind: EntryKind::Learned,
                            path: entry.path.clone(),
                            file_size: entry.file_size,
                            num_rows: entry.num_rows,
                            hashes: entry.hashes.clone(),
                        },
                        share,
                        sources: vec![group],
                    }
                });
                let state = match kept {
                    Some(file) => {
                        self.files.push(Some(file));
                        SlotCarry::Kept(self.files.len() - 1)
                    }
                    None => {
                        fallbacks.note("budget");
                        SlotCarry::Dropped
                    }
                };
                self.slots.insert(slot, state);
            }
        }
    }

    /// Whether `segment` may lose its last live name in plan `i`'s partition: no live
    /// file outside the candidates names it, and no candidate that names it surely
    /// stays live.
    fn judge(
        &mut self,
        i: usize,
        segment: SegmentId,
        decisions: &[Vec<IndexDecision>],
        plans: &[PartitionPlan<'_>],
        namers: &[Namers],
    ) -> Option<usize> {
        if let Some(judged) = self.judged.get(&(i, segment)) {
            return *judged;
        }
        let names = namers[i]
            .candidates
            .get(&segment)
            .map(Vec::as_slice)
            .unwrap_or_default();
        let live = namers[i].live.get(&segment).copied().unwrap_or(0);
        let reachable = names.len() < live
            || names
                .iter()
                .any(|&j| stays_live(decisions[i][j], self.trust_index));
        let judged = (!reachable).then(|| {
            self.groups.push(
                names
                    .iter()
                    .map(|&j| plans[i].candidates[j].path.to_string())
                    .collect(),
            );
            self.groups.len() - 1
        });
        self.judged.insert((i, segment), judged);
        judged
    }

    fn finish(self) -> Carry {
        Carry {
            groups: self.groups,
            files: self.files.into_iter().flatten().collect(),
        }
    }
}

/// A kept entry of a live candidate, read from segments other than its file's own.
struct CarryFile {
    partition: Partition,
    entry: Entry,
    share: PoolShare,
    /// Indexes into `Carry::groups` of every segment that holds a valid entry for the
    /// file; each may lose its last live name in the file's partition.
    sources: Vec<usize>,
}

/// Valid entries that planning used for live candidates and found in a segment other
/// than the one the file names, typically learned entries of files of another writer.
/// A reader finds such a segment only through the live files of the partition that name
/// it. When the upsert removes all of them, the entry would be lost and the file probed
/// again, so the upsert copies the entry into its own segment. An entry whose segment
/// keeps a live name stays where it is, which keeps the segments small.
#[derive(Default)]
pub(crate) struct Carry {
    /// Per segment and partition that may lose its last live name: the paths of the
    /// candidates that name it.
    groups: Vec<Vec<String>>,
    files: Vec<CarryFile>,
}

impl Carry {
    /// The entries to copy into this upsert's segment, as learned entries: those of files
    /// the upsert keeps whose every source segment loses its last live name in the
    /// file's partition. `removed` holds the paths of the files the upsert removes, and
    /// `named` the partitions where a file the upsert adds names its segment (elsewhere
    /// no reader would find the copy either).
    pub(crate) fn into_entries(
        self,
        removed: &HashSet<&str>,
        named: &HashSet<Partition>,
    ) -> Vec<IndexedEntry> {
        let groups = self.groups;
        let unreachable = |g: &usize| {
            groups[*g]
                .iter()
                .all(|path| removed.contains(path.as_str()))
        };
        self.files
            .into_iter()
            .filter(|f| {
                !removed.contains(f.entry.path.as_str())
                    && named.contains(&f.partition)
                    && f.sources.iter().all(unreachable)
            })
            .map(|f| IndexedEntry {
                partition: f.partition,
                entry: f.entry,
                share: f.share,
                from_index: true,
            })
            .collect()
    }
}

/// Read the blocks of `parts` from `segment`, under fetch permits: one for the tail, then
/// one for every byte the read will hold, decoded copies included. The second is taken
/// only after the first is released, so a read never waits on the budget while holding
/// it. The returned permit covers the decoded blocks until the caller drops it.
async fn read_one(
    store: &Arc<dyn ObjectStore>,
    segment: SegmentId,
    signature: u64,
    parts: HashSet<Partition>,
    budgets: &Budgets,
) -> (
    SegmentId,
    Result<SegmentRead, ReadError>,
    Option<FetchPermit>,
) {
    let budget_error = |e: crate::errors::Error| ReadError::new("budget", e.to_string());
    // The tail read may need a second GET for a footer up to the cap: reserve both now.
    let permit = match budgets
        .acquire_fetch(TAIL_HINT as usize + MAX_FOOTER_BYTES)
        .await
    {
        Ok(p) => p,
        Err(e) => return (segment, Err(budget_error(e)), None),
    };
    let tail = match read_segment_tail(store, segment, signature).await {
        Ok(t) => t,
        Err(e) => return (segment, Err(e), None),
    };
    let need = tail.wanted_bytes(Some(&parts));
    // `acquire_fetch` clamps a request over the cap so a huge row group can still run
    // alone; an index read over the cap goes to the probe instead.
    if usize::try_from(need).map_or(true, |n| n > budgets.fetch_cap_bytes()) {
        return (
            segment,
            Err(ReadError::new(
                "too_large",
                format!("{need} bytes over the fetch cap"),
            )),
            None,
        );
    }
    drop(permit);
    let permit = match budgets
        .acquire_fetch(usize::try_from(need).unwrap_or(usize::MAX))
        .await
    {
        Ok(p) => p,
        Err(e) => return (segment, Err(budget_error(e)), None),
    };
    let read = tail.read_blocks(store, Some(&parts)).await;
    (segment, read, Some(permit))
}

#[cfg(test)]
mod tests;
