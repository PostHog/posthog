//! The write side of the PK index in an upsert: file ids, hash collection, entries and
//! the segment PUT.
//!
//! One upsert attempt owns one [`SegmentId`]. Every file it writes is named after it
//! ([`FileIds`]), so a reader finds the segment from the file name. The hashes of each
//! written file are collected while it is written ([`OutputKeys`]), and a probe that read
//! every key of an unindexed file records them too ([`learned_entry`]). The segment is
//! written before the commit, so a live file never names a segment that was not yet
//! attempted; a failed PUT costs only the probes a later upsert then makes.

use std::collections::{BTreeMap, HashMap};
use std::sync::atomic::{AtomicU32, AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use arrow_array::{Array, RecordBatch};
use arrow_cast::{cast_with_options, CastOptions};
use arrow_schema::{DataType, SchemaRef};
use deltalake::kernel::Add;
use deltalake::logstore::ObjectStoreRetryExt;
use deltalake::ObjectStore;
use object_store::PutPayload;
use uuid::Uuid;

use super::format::{Entry, EntryKind, Partition, SegmentBuilder, MAX_ENTRY_HASHES};
use super::metrics;
use super::naming::{file_uuid, parse_data_file, segment_path, SegmentId};
use super::resolve::IndexDecision;
use super::PkIndexMode;
use crate::errors::{Error, Result};
use crate::pkhash::{persisted_signature, KeyHasher};
use crate::pkset::PkSet;
use crate::probecache::{file_key, CollectedKeys, HashPool, KeyCollector, PoolShare, ProbeCache};

/// Process-wide cap on the hashes held for index entries that are not written yet:
/// collected while files are written or probed, until the segment is written and the
/// entries are handed to the probe cache. A collector that cannot reserve gives up, and
/// its file has no entry.
pub const COLLECT_BUDGET_BYTES: usize = 512 * 1024 * 1024;

/// Upload attempts of a segment, as the data-file writer uses.
const PUT_RETRIES: usize = 15;

/// The byte pool behind [`COLLECT_BUDGET_BYTES`].
#[derive(Debug)]
pub(crate) struct IndexPool {
    limit: usize,
    collecting: AtomicUsize,
}

impl IndexPool {
    pub(crate) fn new(limit: usize) -> Arc<Self> {
        Arc::new(Self {
            limit,
            collecting: AtomicUsize::new(0),
        })
    }

    /// The process-wide pool.
    pub(crate) fn global() -> &'static Arc<IndexPool> {
        static GLOBAL: OnceLock<Arc<IndexPool>> = OnceLock::new();
        GLOBAL.get_or_init(|| IndexPool::new(COLLECT_BUDGET_BYTES))
    }

    pub(crate) fn collector(self: &Arc<Self>) -> KeyCollector {
        KeyCollector::new(self.clone())
    }

    /// Bytes reserved right now.
    #[cfg(test)]
    pub(crate) fn reserved(&self) -> usize {
        self.collecting.load(Ordering::Acquire)
    }
}

impl HashPool for IndexPool {
    fn try_reserve(&self, bytes: usize) -> bool {
        let mut cur = self.collecting.load(Ordering::Acquire);
        loop {
            let Some(next) = cur.checked_add(bytes).filter(|n| *n <= self.limit) else {
                return false;
            };
            match self.collecting.compare_exchange_weak(
                cur,
                next,
                Ordering::AcqRel,
                Ordering::Acquire,
            ) {
                Ok(_) => return true,
                Err(actual) => cur = actual,
            }
        }
    }

    fn release(&self, bytes: usize) {
        self.collecting.fetch_sub(bytes, Ordering::AcqRel);
    }

    fn max_entry_bytes(&self) -> usize {
        MAX_ENTRY_HASHES * 8
    }
}

/// File ids of one upsert attempt: UUIDv8s that name its segment, with an ordinal shared
/// by every writer of the attempt.
#[derive(Debug)]
pub(crate) struct FileIds {
    segment: SegmentId,
    next: AtomicU32,
}

impl FileIds {
    pub(crate) fn new(segment: SegmentId) -> Self {
        Self {
            segment,
            next: AtomicU32::new(0),
        }
    }

    pub(crate) fn segment(&self) -> SegmentId {
        self.segment
    }

    /// The id of the next file. Past the 24-bit ordinal space the file gets a UUIDv4,
    /// which no reader maps to this segment, so it is probed like a file of another writer.
    pub(crate) fn next_uuid(&self) -> Uuid {
        let ordinal = self.next.fetch_add(1, Ordering::Relaxed);
        file_uuid(self.segment, ordinal).unwrap_or_else(|_| {
            metrics::fallback("ordinal");
            Uuid::new_v4()
        })
    }
}

/// What one upsert attempt does with the index. `None` (mode `Off`, or PK types without
/// a stable hash) leaves the upsert exactly as it is without the index.
#[derive(Debug)]
pub(crate) struct UpsertIndex {
    pub(crate) mode: PkIndexMode,
    /// Persisted key signature of this table's PK encoding.
    pub(crate) signature: u64,
    pub(crate) partition_col: Option<String>,
    pub(crate) file_ids: Arc<FileIds>,
    pub(crate) pool: Arc<IndexPool>,
}

impl UpsertIndex {
    pub(crate) fn new(
        mode: PkIndexMode,
        primary_keys: &[String],
        pk_types: &[DataType],
        partition_col: Option<&str>,
    ) -> Option<Arc<Self>> {
        if !mode.writes() {
            return None;
        }
        let Some(signature) = persisted_signature(primary_keys, pk_types, partition_col) else {
            metrics::unsupported();
            return None;
        };
        Some(Arc::new(Self {
            mode,
            signature,
            partition_col: partition_col.map(str::to_string),
            file_ids: Arc::new(FileIds::new(SegmentId::random())),
            pool: IndexPool::global().clone(),
        }))
    }

    /// The same settings under a new segment, for a writer that commits its files in
    /// more than one attempt: a compaction writes one segment per bin.
    pub(crate) fn with_new_segment(&self) -> Arc<Self> {
        Arc::new(Self {
            mode: self.mode,
            signature: self.signature,
            partition_col: self.partition_col.clone(),
            file_ids: Arc::new(FileIds::new(SegmentId::random())),
            pool: self.pool.clone(),
        })
    }

    pub(crate) fn reads(&self) -> bool {
        self.mode.reads()
    }

    pub(crate) fn shadow(&self) -> bool {
        self.mode == PkIndexMode::Shadow
    }

    /// The partition of a file with these Remove partition values.
    pub(crate) fn partition_of(
        &self,
        values: Option<&HashMap<String, Option<String>>>,
    ) -> Partition {
        match values {
            Some(values) => partition_of(values, self.partition_col.as_deref()),
            None => partition_of(&HashMap::new(), self.partition_col.as_deref()),
        }
    }

    /// Whether a probe of this file should record its keys as a learned entry: the file
    /// has no valid entry as far as this upsert knows. Without index reads, a file whose
    /// name points at a segment is taken to have its written entry.
    pub(crate) fn should_learn(&self, path: &str, decision: IndexDecision) -> bool {
        match decision {
            IndexDecision::Unknown(_) => true,
            IndexDecision::Undecided => parse_data_file(path).is_none(),
            IndexDecision::Cache { .. } | IndexDecision::Index { .. } => false,
        }
    }
}

/// The partition of a file from its raw Add/Remove partition values. A missing or empty
/// value is the NULL partition, as Delta defines it.
pub(crate) fn partition_of(
    values: &HashMap<String, Option<String>>,
    partition_col: Option<&str>,
) -> Partition {
    match partition_col {
        None => Partition::Unpartitioned,
        Some(col) => match values.get(col) {
            Some(Some(v)) if !v.is_empty() => Partition::Value(v.clone()),
            _ => Partition::Null,
        },
    }
}

/// Counts of why the index was not used, by reason; each count also goes to the
/// `deltalite_pk_index_fallback_total` metric.
#[derive(Debug, Default, Clone)]
pub(crate) struct Fallbacks(pub(crate) BTreeMap<&'static str, usize>);

impl Fallbacks {
    pub(crate) fn note(&mut self, reason: &'static str) {
        metrics::fallback(reason);
        *self.0.entry(reason).or_default() += 1;
    }

    /// Add counts already reported to the metric.
    pub(crate) fn absorb(&mut self, other: Fallbacks) {
        for (reason, n) in other.0 {
            *self.0.entry(reason).or_default() += n;
        }
    }

    pub(crate) fn merge_into(self, out: &mut BTreeMap<&'static str, usize>) {
        for (reason, n) in self.0 {
            *out.entry(reason).or_default() += n;
        }
    }
}

/// An entry for the segment, with the pool share that accounts for its hashes.
pub(crate) struct IndexedEntry {
    pub(crate) partition: Partition,
    pub(crate) entry: Entry,
    pub(crate) share: PoolShare,
    /// Copied from another segment rather than computed from the file's rows in this
    /// process (see [`crate::pkhash::index_derived_signature`]).
    pub(crate) from_index: bool,
}

/// The entry a probe learned for a file without a valid one: the probe read all
/// `footer_rows` rows of the file at `path` and found no source key. `None` (with the
/// reason counted) when the collector gave up or the Add stats disagree with the footer.
pub(crate) fn learned_entry(
    path: &str,
    size: u64,
    num_records: Option<u64>,
    partition: Partition,
    footer_rows: i64,
    collector: KeyCollector,
    fallbacks: &mut Fallbacks,
) -> Option<IndexedEntry> {
    let Some(num_records) = num_records else {
        fallbacks.note("no_num_records");
        return None;
    };
    if u64::try_from(footer_rows).ok() != Some(num_records) {
        fallbacks.note("row_count");
        return None;
    }
    let Some(keys) = collector.finish() else {
        fallbacks.note("budget");
        return None;
    };
    let (hashes, share) = keys.into_parts();
    Some(IndexedEntry {
        partition,
        from_index: false,
        entry: Entry {
            kind: EntryKind::Learned,
            path: path.to_string(),
            file_size: size,
            num_rows: num_records,
            hashes,
        },
        share,
    })
}

/// Where [`OutputKeys`] keeps the hashes of the files a partition writes.
enum KeyTarget {
    /// The probe cache, as without the index.
    Cache(Arc<ProbeCache>),
    /// Index entries; they reach the probe cache after the commit too.
    Index(Arc<IndexPool>),
}

/// The hashes of one written file, with what its entry needs from the Add.
struct WrittenKeys {
    /// Path relative to the table root (see `OutputKeys::note_flush`).
    path: String,
    size: u64,
    num_records: Option<u64>,
    partition_values: HashMap<String, Option<String>>,
    /// Rows the collector saw for the file.
    rows: u64,
    keys: CollectedKeys,
}

/// Collects the key hashes of each file a partition writes, so that the next upsert does
/// not probe a file this one wrote. Every batch the writer receives is in the table
/// schema with the partition column, so its PK columns encode exactly as a later probe
/// of the written file encodes them.
pub(crate) struct OutputKeys {
    target: KeyTarget,
    pk_idx: Vec<usize>,
    pk_types: Vec<DataType>,
    current: Option<KeyCollector>,
    current_rows: u64,
    done: Vec<WrittenKeys>,
    fallbacks: Fallbacks,
}

impl OutputKeys {
    /// Hashes for the probe cache, kept against the cache's in-flight pool.
    pub(crate) fn for_cache(
        cache: Arc<ProbeCache>,
        table_schema: &SchemaRef,
        primary_keys: &[String],
    ) -> Result<Self> {
        Self::new(KeyTarget::Cache(cache), table_schema, primary_keys)
    }

    /// Hashes for index entries, kept against the index pool.
    pub(crate) fn for_index(
        pool: Arc<IndexPool>,
        table_schema: &SchemaRef,
        primary_keys: &[String],
    ) -> Result<Self> {
        Self::new(KeyTarget::Index(pool), table_schema, primary_keys)
    }

    fn new(target: KeyTarget, table_schema: &SchemaRef, primary_keys: &[String]) -> Result<Self> {
        let mut pk_idx = Vec::with_capacity(primary_keys.len());
        let mut pk_types = Vec::with_capacity(primary_keys.len());
        for pk in primary_keys {
            let idx = table_schema.index_of(pk).map_err(|_| {
                Error::SchemaMismatch(format!(
                    "primary key column '{pk}' not found in table schema"
                ))
            })?;
            pk_idx.push(idx);
            pk_types.push(table_schema.field(idx).data_type().clone());
        }
        let mut keys = Self {
            target,
            pk_idx,
            pk_types,
            current: None,
            current_rows: 0,
            done: Vec::new(),
            fallbacks: Fallbacks::default(),
        };
        keys.current = keys.collector();
        Ok(keys)
    }

    fn collector(&self) -> Option<KeyCollector> {
        match &self.target {
            KeyTarget::Cache(cache) => cache.collector(),
            KeyTarget::Index(pool) => Some(pool.collector()),
        }
    }

    /// Record the keys of `batch`, which goes into the open output file.
    pub(crate) fn note_write(&mut self, pkset: &PkSet, batch: &RecordBatch) -> Result<()> {
        self.note_write_hashed(pkset.hasher(), batch)
    }

    /// [`Self::note_write`] for a writer without a key set (a compaction).
    pub(crate) fn note_write_hashed(
        &mut self,
        hasher: &KeyHasher,
        batch: &RecordBatch,
    ) -> Result<()> {
        let Some(hashes) = self
            .current
            .as_mut()
            .and_then(|c| c.reserve(batch.num_rows()))
        else {
            return Ok(());
        };
        let cast_opts = CastOptions {
            safe: false,
            ..Default::default()
        };
        let mut cols: Vec<Arc<dyn Array>> = Vec::with_capacity(self.pk_idx.len());
        for (&ci, ty) in self.pk_idx.iter().zip(&self.pk_types) {
            let col = batch.column(ci);
            cols.push(if col.data_type() == ty {
                col.clone()
            } else {
                cast_with_options(col, ty, &cast_opts)?
            });
        }
        hasher.hash_columns(&cols, batch.num_rows(), hashes)?;
        self.current_rows += batch.num_rows() as u64;
        Ok(())
    }

    /// Attach the keys recorded so far to the file a flush closed, if it closed one.
    pub(crate) fn note_flush(&mut self, new_adds: &[Add]) {
        if new_adds.is_empty() {
            return;
        }
        let next = self.collector();
        let finished = std::mem::replace(&mut self.current, next);
        let rows = std::mem::take(&mut self.current_rows);
        let index = matches!(self.target, KeyTarget::Index(_));
        // One partition per writer gives one file per flush; anything else is not kept.
        match (new_adds, finished.and_then(KeyCollector::finish)) {
            ([add], Some(keys)) => self.done.push(WrittenKeys {
                // The snapshot reports a file by the path its Add was written with. The
                // probe-cache key has always decoded it, which only differs for partition
                // values that need escaping; index entries must match exactly.
                path: if index {
                    add.path.clone()
                } else {
                    percent_encoding::percent_decode_str(&add.path)
                        .decode_utf8_lossy()
                        .into_owned()
                },
                size: u64::try_from(add.size).unwrap_or(u64::MAX),
                num_records: index.then(|| num_records(add)).flatten(),
                partition_values: if index {
                    add.partition_values.clone()
                } else {
                    HashMap::new()
                },
                rows,
                keys,
            }),
            ([_], None) if index => self.fallbacks.note("budget"),
            _ if index => {
                for _ in new_adds {
                    self.fallbacks.note("multi_file");
                }
            }
            _ => {}
        }
    }

    /// Probe-cache keys and hashes of the written files.
    pub(crate) fn into_written(self, table_url: &str) -> Vec<(String, CollectedKeys)> {
        self.done
            .into_iter()
            .map(|w| (file_key(table_url, &w.path), w.keys))
            .collect()
    }

    /// The entries of the written files, and the reasons files have none. A file whose
    /// collected rows differ from its Add's `numRecords` has none: its hashes would not
    /// describe the file.
    pub(crate) fn into_entries(
        self,
        partition_col: Option<&str>,
    ) -> (Vec<IndexedEntry>, Fallbacks) {
        let mut fallbacks = self.fallbacks;
        let mut out = Vec::with_capacity(self.done.len());
        for w in self.done {
            let Some(num_records) = w.num_records else {
                fallbacks.note("no_num_records");
                continue;
            };
            if num_records != w.rows {
                tracing::error!(
                    path = %w.path,
                    num_records,
                    collected_rows = w.rows,
                    "pk index: collected rows differ from the written file's row count"
                );
                fallbacks.note("row_count");
                continue;
            }
            let (hashes, share) = w.keys.into_parts();
            out.push(IndexedEntry {
                partition: partition_of(&w.partition_values, partition_col),
                from_index: false,
                entry: Entry {
                    kind: EntryKind::Written,
                    path: w.path,
                    file_size: w.size,
                    num_rows: num_records,
                    hashes,
                },
                share,
            });
        }
        (out, fallbacks)
    }
}

/// `numRecords` of an Add's stats.
fn num_records(add: &Add) -> Option<u64> {
    let stats: serde_json::Value = serde_json::from_str(add.stats.as_deref()?).ok()?;
    stats.get("numRecords")?.as_u64()
}

/// What the index did in one partition worker.
#[derive(Default)]
pub(crate) struct PartitionIndexOutcome {
    /// Candidates the index decided without a read (mode `On`).
    pub(crate) index_decided: usize,
    pub(crate) shadow_false_negatives: usize,
    pub(crate) shadow_false_positives: usize,
    /// Written and learned entries for the segment.
    pub(crate) entries: Vec<IndexedEntry>,
    pub(crate) fallbacks: Fallbacks,
    /// Decoded paths of the files the partition removes, when the upsert reads the
    /// index: they decide which entries it carries into its segment.
    pub(crate) removed: Vec<String>,
}

impl PartitionIndexOutcome {
    /// Shadow mode: compare the index decision of a file with what its probe found. The
    /// probe result is the one used.
    pub(crate) fn shadow_check(&mut self, decision: IndexDecision, probe_hit: bool, path: &str) {
        let IndexDecision::Index { hit } = decision else {
            return;
        };
        match (hit, probe_hit) {
            (false, true) => {
                metrics::shadow_mismatch("false_negative");
                tracing::error!(
                    path,
                    "pk index shadow: the index said the file holds no source key, the probe found one"
                );
                self.shadow_false_negatives += 1;
            }
            (true, false) => {
                metrics::shadow_mismatch("false_positive");
                tracing::debug!(
                    path,
                    "pk index shadow: index hit, probe miss (hash collision)"
                );
                self.shadow_false_positives += 1;
            }
            _ => {}
        }
    }
}

/// What writing the segment of an upsert did.
#[derive(Debug, Default, Clone, Copy)]
pub(crate) struct SegmentWriteStats {
    pub(crate) entries_written: usize,
    pub(crate) learned_entries: usize,
    pub(crate) bytes: usize,
    pub(crate) write_ms: u64,
    pub(crate) failed: bool,
}

/// The segment of one upsert attempt, from its entries to the PUT and on to the cache.
pub(crate) struct SegmentAssembly {
    builder: SegmentBuilder,
    /// Pool shares of the entries' hashes, released when the assembly is dropped.
    shares: Vec<PoolShare>,
    stats: SegmentWriteStats,
    /// Paths of the entries copied from other segments.
    from_index: std::collections::HashSet<String>,
}

impl SegmentAssembly {
    pub(crate) fn new(index: &UpsertIndex) -> Self {
        Self {
            builder: SegmentBuilder::new(index.file_ids.segment(), index.signature),
            shares: Vec::new(),
            stats: SegmentWriteStats::default(),
            from_index: std::collections::HashSet::new(),
        }
    }

    /// The segment the assembly writes.
    pub(crate) fn segment(&self) -> SegmentId {
        self.builder.segment()
    }

    /// Bytes the entries' hashes and paths hold.
    pub(crate) fn approx_bytes(&self) -> usize {
        self.builder.approx_bytes()
    }

    pub(crate) fn add(&mut self, e: IndexedEntry, fallbacks: &mut Fallbacks) {
        let kind = e.entry.kind;
        if e.from_index {
            self.from_index.insert(e.entry.path.clone());
        }
        if self.builder.add(e.partition, e.entry) {
            match kind {
                EntryKind::Written => self.stats.entries_written += 1,
                EntryKind::Learned => self.stats.learned_entries += 1,
            }
            self.shares.push(e.share);
        } else {
            // Dropping the share releases the hashes' reservation now.
            fallbacks.note("entry_too_large");
        }
    }

    /// PUT the segment, if it has any entry. A failure is counted, never returned: the
    /// commit goes ahead and readers probe the files whose segment is missing.
    pub(crate) async fn put(&mut self, store: &Arc<dyn ObjectStore>) -> SegmentWriteStats {
        if self.builder.is_empty() {
            metrics::segment_write("empty", 0);
            return self.stats;
        }
        let started = Instant::now();
        let created_unix_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0);
        let bytes = self.builder.encode(created_unix_ms);
        let len = bytes.len();
        let path = segment_path(self.builder.segment());
        // Readers refuse a footer over the cap, so such a segment would only cost a PUT.
        if crate::pkindex::format::decode_trailer(&bytes).is_err_and(|e| e.reason == "bounds") {
            metrics::segment_write("footer_too_large", 0);
            tracing::warn!(path = %path, "pk index: segment footer over the cap, not written");
            self.stats.failed = true;
            self.stats.write_ms = started.elapsed().as_millis() as u64;
            return self.stats;
        }
        match store
            .put_with_retries(&path, PutPayload::from_bytes(bytes), PUT_RETRIES)
            .await
        {
            Ok(_) => {
                metrics::segment_write("ok", len as u64);
                metrics::learned_entries(self.stats.learned_entries);
                self.stats.bytes = len;
            }
            Err(e) => {
                metrics::segment_write("error", 0);
                tracing::warn!(path = %path, error = %e, "pk index: segment write failed");
                self.stats.failed = true;
            }
        }
        self.stats.write_ms = started.elapsed().as_millis() as u64;
        self.stats
    }

    /// Hand every entry's hashes to the probe cache, once the commit made the files of
    /// the written entries live.
    /// Store the entries in the probe cache once the commit landed. Entries copied from
    /// other segments go under the index-derived signature, and only when `trust_index`
    /// (mode `On`); the others were computed from rows this process read or wrote.
    pub(crate) fn store_in_cache(
        self,
        cache: &ProbeCache,
        table_url: &str,
        signature: u64,
        trust_index: bool,
    ) {
        let derived = crate::pkhash::index_derived_signature(signature);
        for (_, entry) in self.builder.into_entries() {
            let sig = if !self.from_index.contains(&entry.path) {
                signature
            } else if trust_index {
                derived
            } else {
                continue;
            };
            cache.insert(file_key(table_url, &entry.path), sig, entry.hashes);
        }
    }
}

#[cfg(test)]
mod tests;
